"""Readiness fails closed: no probe is not a pass, and Temporal is part of being ready.

A deployment that has credentials but has never asked its dependencies anything is configured, not
ready. These tests drive the same provider the exported application uses, with a deterministic
Temporal probe instead of a live cluster.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from finance_platform.api import app as app_module
from finance_platform.api.app import create_app
from finance_platform.config import Environment, Settings
from finance_platform.integrations.base import CapabilityReason, MalformedResponse
from finance_platform.integrations.frappe.client import FrappeClient
from finance_platform.integrations.readiness import (
    CapabilityCheck,
    CapabilityReport,
    TemporalConnectionProbe,
    TemporalUnreachable,
    check_temporal,
    deployment_capabilities,
    deployment_readiness,
)
from tests.harness import PermissiveAuthorizer


class OkProbe:
    def probe(self) -> None:
        return None


class FailingProbe:
    def __init__(self, reason: str = "connection refused") -> None:
        self.reason = reason
        self.calls = 0

    def probe(self) -> None:
        self.calls += 1
        raise TemporalUnreachable(f"Temporal at temporal.internal:7233 did not answer: {self.reason}")


def production_settings(**overrides) -> Settings:  # type: ignore[no-untyped-def]
    values = dict(
        environment=Environment.PRODUCTION,
        idempotency_db_path="/var/lib/finance-platform/idempotency.db",
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "api_key": "k",
            "api_secret": "s",
            "allow_direct_credentials": True,
            "integration_user": "finplat-agency@example.test",
            "company": "Agency Studio LLC",
        },
        euron={"base_url": "https://euron.test", "api_key": "k", "project_id": "p"},
        frappe_press={"base_url": "https://press.test", "api_key": "k", "api_secret": "s"},
        docling={"base_url": "https://docling.test"},
        openbao={"base_url": "https://bao.test", "token": "t"},
        temporal={"host": "temporal.internal:7233"},
    )
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


# -- the default application --------------------------------------------
def test_the_default_exported_app_exists_and_reports_a_probe_state():
    """The module-level app is the one a deployment serves; it reports what it did and did not ask."""
    assert app_module.app is not None
    client = TestClient(app_module.app)
    body = client.get("/readyz").json()
    assert "capabilities_probed" in body
    assert "unverified" in body


def test_the_default_provider_probes_temporal_and_a_failure_prevents_readiness():
    probe = FailingProbe()
    client = TestClient(create_app(production_settings(), temporal_probe=probe))
    response = client.get("/readyz")
    body = response.json()
    assert response.status_code == 503
    assert probe.calls == 1
    assert "temporal:connectivity" in body["dependency_missing"]
    assert body["dependencies"]["temporal"] == "unhealthy"


def test_a_reachable_temporal_is_reported_healthy():
    client = TestClient(create_app(production_settings(), temporal_probe=OkProbe()))
    body = client.get("/readyz").json()
    assert body["dependencies"]["temporal"] == "healthy"
    assert body["dependency_missing"] == []


def test_liveness_is_not_coupled_to_the_readiness_probe():
    calls: list[int] = []

    def capabilities() -> CapabilityReport:
        calls.append(1)
        return CapabilityReport()

    client = TestClient(create_app(production_settings(), capabilities=capabilities))
    assert client.get("/healthz").status_code == 200
    assert calls == []
    client.get("/readyz")
    assert len(calls) == 1


# -- configuration is not readiness -------------------------------------
def test_production_without_a_probe_is_not_ready():
    report = deployment_readiness(production_settings(), None)
    assert report.required_missing == ()
    assert report.probe == "not_probed"
    assert report.ready is False
    assert report.scope == "configuration_only"


def test_production_with_missing_integrations_is_not_ready():
    settings = Settings(environment=Environment.PRODUCTION)
    report = deployment_readiness(settings, CapabilityReport(()))
    assert report.ready is False
    assert "agency_frappe" in report.required_missing


def test_production_with_an_unprobed_temporal_is_not_ready():
    report = deployment_readiness(
        production_settings(),
        CapabilityReport((CapabilityCheck("crm:CRM Lead", True),)),
    )
    assert "temporal:not_probed" in report.dependency_missing
    assert report.ready is False


def test_healthy_injected_dependencies_produce_a_ready_report():
    report = deployment_readiness(
        production_settings(),
        CapabilityReport(
            (
                CapabilityCheck("crm:CRM Lead", True),
                CapabilityCheck("agency_erpnext:Customer", True),
                CapabilityCheck("temporal:connectivity", True),
            )
        ),
    )
    assert report.ready is True
    assert report.scope == "configuration_and_capabilities"
    assert report.dependencies["temporal"] == "healthy"


def test_a_missing_capability_keeps_the_deployment_out_of_the_ready_set():
    report = deployment_readiness(
        production_settings(),
        CapabilityReport(
            (
                CapabilityCheck("crm:CRM Lead", False, "the CRM DocType is not readable"),
                CapabilityCheck("temporal:connectivity", True),
            )
        ),
    )
    assert report.ready is False
    assert report.capability_missing == ("crm:CRM Lead",)


def test_the_report_names_what_it_cannot_prove():
    report = deployment_readiness(production_settings(), CapabilityReport(()))
    assert any("write" in item for item in report.unverified)
    assert any("per-customer" in item for item in report.unverified)


# -- the probes themselves ----------------------------------------------
def test_an_unreachable_temporal_is_not_healthy():
    async def refuse(host: str, namespace: str):  # type: ignore[no-untyped-def]
        raise OSError("connection refused")

    probe = TemporalConnectionProbe("temporal.internal:7233", connect=refuse)
    check = check_temporal(probe)
    assert check.available is False
    assert "did not answer" in check.detail


def test_a_temporal_probe_that_times_out_is_not_healthy():
    import asyncio

    async def hang(host: str, namespace: str):  # type: ignore[no-untyped-def]
        await asyncio.sleep(5)

    probe = TemporalConnectionProbe("temporal.internal:7233", timeout_seconds=0.01, connect=hang)
    assert check_temporal(probe).available is False


def test_no_temporal_probe_is_reported_as_unavailable_not_as_healthy():
    check = check_temporal(None)
    assert check.available is False
    assert "not established" in check.detail


def test_the_capability_provider_probes_only_configured_integrations():
    settings = Settings(environment=Environment.LOCAL)
    report = deployment_capabilities(settings, temporal_probe=FailingProbe())
    assert report.checks == ()


# -- the DocType probe reads the response, not the status code ----------
def _client(handler) -> FrappeClient:  # type: ignore[no-untyped-def]
    return FrappeClient(
        "https://erp.example.test",
        api_key="k",
        api_secret="s",
        client=httpx.Client(
            base_url="https://erp.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
        authorizer=PermissiveAuthorizer(),
    )


def test_a_two_hundred_with_a_null_body_is_not_a_readable_doctype():
    """A malformed answer is its own reason now, and it is still never a readable DocType."""
    client = _client(lambda _request: httpx.Response(200, json={"data": None}))
    probe = client.probe_doctype("CRM Lead")
    assert probe.available is False
    assert probe.reason is CapabilityReason.MALFORMED
    assert client.doctype_available("CRM Lead") is False


def test_a_two_hundred_with_an_html_page_is_not_a_readable_doctype():
    client = _client(
        lambda _request: httpx.Response(200, text="<html>login</html>", headers={"content-type": "text/html"})
    )
    with pytest.raises(Exception):
        client.doctype_available("CRM Lead")


def test_a_two_hundred_with_a_data_object_is_not_a_readable_doctype():
    """Same: the reason names the malformed answer instead of raising past the caller."""
    client = _client(lambda _request: httpx.Response(200, json={"data": {"name": "CRM-LEAD-1"}}))
    probe = client.probe_doctype("CRM Lead")
    assert probe.available is False
    assert probe.reason is CapabilityReason.MALFORMED
    assert client.doctype_available("CRM Lead") is False


def test_a_valid_empty_list_proves_the_doctype_is_readable():
    client = _client(lambda _request: httpx.Response(200, json={"data": []}))
    assert client.doctype_available("CRM Lead") is True


def test_a_valid_row_list_proves_the_doctype_is_readable():
    client = _client(lambda _request: httpx.Response(200, json={"data": [{"name": "CRM-LEAD-1"}]}))
    assert client.doctype_available("CRM Lead") is True


def test_a_not_found_and_a_forbidden_answer_are_both_unavailable():
    assert (
        _client(lambda _r: httpx.Response(404, json={"exc_type": "DoesNotExistError"})).doctype_available(
            "CRM Lead"
        )
        is False
    )
    assert (
        _client(lambda _r: httpx.Response(403, json={"exc_type": "PermissionError"})).doctype_available(
            "CRM Lead"
        )
        is False
    )


def test_a_rejected_credential_during_the_probe_is_not_read_as_a_missing_app():
    from finance_platform.integrations.base import AuthenticationError

    client = _client(lambda _r: httpx.Response(401, json={"exc_type": "AuthenticationError"}))
    with pytest.raises(AuthenticationError):
        client.doctype_available("CRM Lead")
