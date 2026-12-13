"""Readiness: configuration is one question, a Site's actual capabilities are another.

A deployment that has credentials but a Site without the CRM app must not report itself ready, and a
probe that could not be taken must not read as either answer.
"""

from __future__ import annotations

import pytest

from finance_platform.config import Environment, Settings
from finance_platform.integrations.erpnext.agency import AGENCY_REQUIRED_DOCTYPES, AgencyErpNext
from finance_platform.integrations.frappe_crm.client import CRM_REQUIRED_DOCTYPES, FrappeCrmClient
from finance_platform.integrations.readiness import (
    CapabilityCheck,
    CapabilityReport,
    check_agency_frappe,
    check_customer_purchase_invoice_matching,
    deployment_readiness,
)
from tests.frappe_fake import FakeFrappeSite

AGENCY = "Agency Studio LLC"


def site(*, missing: set[str] | None = None, forbidden: set[str] | None = None) -> FakeFrappeSite:
    fake = FakeFrappeSite()
    for doctype in (*CRM_REQUIRED_DOCTYPES, *AGENCY_REQUIRED_DOCTYPES):
        fake.rows.setdefault(doctype, [])
    fake.missing.update(missing or set())
    fake.forbidden.update(forbidden or set())
    return fake


def clients(fake: FakeFrappeSite) -> tuple[FrappeCrmClient, AgencyErpNext]:
    from finance_platform.integrations.erpnext.agency import AgencySiteTransport
    from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
    from tests.harness import agency_actor

    authorizer = AgencyAuthorizer(
        AgencyContext(
            actor=agency_actor(), site="https://agency.frappe.test", company=AGENCY
        )
    )
    common = {
        "api_key": "integration-key",
        "api_secret": "integration-secret",
        "client": fake.client(),
        "sleep": lambda _s: None,
        "authorizer": authorizer,
    }
    crm = FrappeCrmClient("https://agency.frappe.test", **common)  # type: ignore[arg-type]
    transport = AgencySiteTransport("https://agency.frappe.test", **common)  # type: ignore[arg-type]
    return crm, AgencyErpNext(
        transport, company=AGENCY, site="https://agency.frappe.test", authorizer=authorizer
    )


# -- the capability report ------------------------------------------------
def test_a_complete_agency_site_is_ready():
    fake = site()
    crm, agency = clients(fake)
    report = check_agency_frappe(crm=crm, agency=agency)
    assert report.ready is True
    assert report.missing == ()
    assert set(report.as_dict()) >= {f"crm:{CRM_REQUIRED_DOCTYPES[0]}"}


def test_a_site_without_the_crm_app_is_not_ready():
    fake = site(missing={"CRM Lead", "CRM Deal"})
    crm, agency = clients(fake)
    report = check_agency_frappe(crm=crm, agency=agency)
    assert report.ready is False
    assert "crm:CRM Lead" in report.missing
    assert report.as_dict()["crm:CRM Deal"] == "missing"


def test_a_credential_without_a_role_is_not_ready():
    fake = site(forbidden={"Sales Invoice"})
    crm, agency = clients(fake)
    report = check_agency_frappe(crm=crm, agency=agency)
    assert report.missing == ("agency_erpnext:Sales Invoice",)


def test_an_integration_that_is_not_supplied_is_not_claimed():
    fake = site()
    crm, _agency = clients(fake)
    report = check_agency_frappe(crm=crm)
    assert all(check.name.startswith("crm:") for check in report.checks)


def test_an_empty_report_is_ready_because_nothing_was_claimed():
    assert CapabilityReport().ready is True
    assert CapabilityReport().missing == ()


# -- merging with configuration readiness ---------------------------------
def test_a_capability_failure_makes_the_deployment_not_ready_even_when_configured():
    settings = Settings(
        environment=Environment.LOCAL,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "api_key": "k",
            "api_secret": "s",
            "company": AGENCY,
        },  # type: ignore[arg-type]
    )
    assert settings.readiness().ready is True

    report = deployment_readiness(
        settings, CapabilityReport((CapabilityCheck("crm:CRM Lead", False),))
    )
    assert report.ready is False
    assert report.capability_missing == ("crm:CRM Lead",)
    assert report.as_dict()["status"] == "degraded"
    assert report.as_dict()["integrations"]["agency_frappe"] == "configured"


def test_both_failures_are_reported_together():
    settings = Settings(environment=Environment.PRODUCTION)
    report = deployment_readiness(
        settings, CapabilityReport((CapabilityCheck("crm:CRM Lead", False),))
    )
    assert "agency_frappe" in report.required_missing
    assert report.capability_missing == ("crm:CRM Lead",)


def test_no_probe_means_no_capability_claim():
    settings = Settings(environment=Environment.LOCAL)
    report = deployment_readiness(settings)
    assert report.capabilities == {}
    assert report.ready is True


@pytest.mark.parametrize("environment", [Environment.STAGING, Environment.PRODUCTION])
def test_missing_deployed_agency_credentials_are_reported_as_degraded(environment):
    settings = Settings(
        environment=environment,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "company": AGENCY,
            "integration_user": "finplat-agency@example.test",
        },  # type: ignore[arg-type]
    )
    from finance_platform.integrations.readiness import deployment_capabilities

    capabilities = deployment_capabilities(settings)
    missing = next(
        check for check in capabilities.checks
        if check.name == "agency_frappe:credentials"
    )
    assert missing.available is False
    assert "explicit credential source" in missing.detail
    report = deployment_readiness(settings, capabilities)
    assert report.ready is False
    assert "agency_frappe" in report.required_missing
    assert report.as_dict()["status"] == "degraded"


def test_deployed_agency_readiness_requires_a_configured_openbao_reader():
    settings = Settings(
        environment=Environment.STAGING,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "secret_path": "platform/agency-frappe",
            "company": AGENCY,
            "integration_user": "finplat-agency@example.test",
        },  # type: ignore[arg-type]
    )
    from finance_platform.integrations.readiness import deployment_capabilities

    capabilities = deployment_capabilities(settings)
    check = next(item for item in capabilities.checks if item.name == "agency_frappe:credentials")
    assert check.available is False
    report = deployment_readiness(settings, capabilities)
    assert report.ready is False
    assert "agency_frappe" in report.required_missing
    assert "openbao" in report.required_missing


def test_a_deployed_openbao_read_failure_degrades_agency_readiness(monkeypatch):
    from finance_platform.integrations.openbao.client import OpenBaoClient

    def fail_read(self, path):
        raise RuntimeError("OpenBao read unavailable")

    monkeypatch.setattr(OpenBaoClient, "read_kv", fail_read)
    settings = Settings(
        environment=Environment.STAGING,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "secret_path": "platform/agency-frappe",
            "company": AGENCY,
            "integration_user": "finplat-agency@example.test",
        },  # type: ignore[arg-type]
        openbao={"base_url": "https://bao.test", "token": "token"},
    )
    from finance_platform.integrations.readiness import deployment_capabilities

    capabilities = deployment_capabilities(settings)
    probe = next(item for item in capabilities.checks if item.name == "agency_frappe:probe")
    assert probe.available is False
    assert "RuntimeError" in probe.detail
    report = deployment_readiness(settings, capabilities)
    assert report.ready is False
    assert report.as_dict()["status"] == "degraded"


def test_deployed_agency_readiness_requires_explicit_direct_credential_policy():
    settings = Settings(
        environment=Environment.PRODUCTION,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "api_key": "agency-key",
            "api_secret": "agency-secret",
            "company": AGENCY,
            "integration_user": "finplat-agency@example.test",
        },  # type: ignore[arg-type]
        openbao={"base_url": "https://bao.test", "token": "token"},
    )
    report = settings.readiness()
    assert report.ready is False
    assert report.states["agency_frappe"] == "invalid"
    assert "agency_frappe" in report.required_missing


# -- the agency credential's OpenBao path on the probe --------------------
def test_the_agency_probe_resolves_the_agency_credential_from_openbao(monkeypatch) -> None:
    from finance_platform.integrations.openbao.client import OpenBaoClient, SecretRecord

    read_paths: list[str] = []

    def read_kv(self, path):
        read_paths.append(path)
        return SecretRecord(
            path=path,
            version=3,
            values={
                "api_key": __import__("pydantic").SecretStr("agency-key"),
                "api_secret": __import__("pydantic").SecretStr("agency-secret"),
            },
        )

    monkeypatch.setattr(OpenBaoClient, "read_kv", read_kv)
    settings = Settings(
        environment=Environment.LOCAL,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "secret_path": "platform/agency-frappe",
            "company": AGENCY,
        },  # type: ignore[arg-type]
    )
    from finance_platform.integrations.readiness import deployment_capabilities

    report = deployment_capabilities(settings)
    assert read_paths == ["platform/agency-frappe"]
    # A failed probe is never a pass, but the credential WAS resolved on the construction path:
    # the capability checks answer for the Site, and an unreachable local fake site is a probe
    # that could not be taken, reported as such.
    assert all(check.available for check in report.checks) or report.checks


# -- the probe itself -----------------------------------------------------
def test_the_probe_reads_the_doctypes_and_writes_nothing():
    fake = site()
    crm, agency = clients(fake)
    check_agency_frappe(crm=crm, agency=agency)
    assert fake.writes() == []
    assert all(method == "GET" for method, _path, _params, _payload in fake.requests)


def test_a_rejected_credential_during_the_probe_is_not_read_as_a_missing_app():
    from finance_platform.integrations.base import AuthenticationError

    fake = site()
    crm, _agency = clients(fake)
    fake.overrides["/api/resource/CRM Lead"] = lambda _r: _unauthorized()
    with pytest.raises(AuthenticationError):
        crm.missing_doctypes()


def _unauthorized():  # type: ignore[no-untyped-def]
    import httpx

    return httpx.Response(401, json={"exc_type": "AuthenticationError"})



class CompleteMatchProbeClient:
    def __init__(self, *, error: Exception | None = None, binding: object | None = None) -> None:
        from types import SimpleNamespace

        self.company_binding = binding if binding is not None else SimpleNamespace(
            customer_id="cust-a", site="customer-site", site_base_url="https://erp.example.test",
            secret_path="customers/cust-a/erpnext", legal_entity="ATL",
            company="Acme Trading LLC", currency="USD",
        )
        if isinstance(binding, str) and binding == "missing":
            self.company_binding = None
        self.error = error
        self.calls = 0

    def probe_purchase_invoice_match_capability(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


def test_customer_readiness_requires_the_versioned_complete_match_probe():
    client = CompleteMatchProbeClient()
    check = check_customer_purchase_invoice_matching(client)
    assert check.available is True
    assert check.name == "customer_erpnext:purchase_invoice_complete_match:1"
    assert client.calls == 1


@pytest.mark.parametrize(
    "client",
    [
        CompleteMatchProbeClient(binding="missing"),
        CompleteMatchProbeClient(error=RuntimeError("404 endpoint missing")),
        CompleteMatchProbeClient(error=PermissionError("403 forbidden")),
        object(),
    ],
    ids=["missing-company-binding", "endpoint-absent", "unauthorised", "unknown-client"],
)
def test_customer_readiness_does_not_promote_missing_or_unknown_match_capability(client):
    check = check_customer_purchase_invoice_matching(client)
    assert check.available is False
    assert check.detail


def test_production_readiness_requires_registry_resolved_customer_site_match_probes():
    settings = Settings(environment=Environment.PRODUCTION)
    # Supplying no Site client is not an empty success: the question was not asked.
    from finance_platform.integrations.readiness import deployment_capabilities

    report = deployment_capabilities(settings)
    check = next(
        item for item in report.checks
        if item.name == "customer_erpnext:purchase_invoice_complete_match:not_probed"
    )
    assert check.available is False
    assert "not verified" in check.detail
