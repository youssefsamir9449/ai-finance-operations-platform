"""The platform's Agency connection verification against a scripted Agency Site.

The fake Site answers the exact routes the verification reads - the whitelisted identity and
version endpoints, the extension's version and connection-facts endpoints, and the Company and
singleton resource routes - and can be told to fail in each way a real Site can: an invalid
credential, a permission refusal, a wrong identity, a missing app, a wrong version, a missing
Company, an open native gate, wrong CRM settings, a missing extension endpoint, a timeout.

These are fake-Site contract tests. They prove the verification's own behaviour: that every claim
comes from the Site's answer, that failures are classified into distinct statuses instead of being
collapsed, that nothing mutating is ever sent, and that no credential appears in any report. What
they cannot prove is anything about a real Frappe deployment; that is the live Agency acceptance.
"""

from __future__ import annotations

import json
import typing
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from pydantic import SecretStr

from finance_platform.integrations.base import AuthenticationError
from finance_platform.integrations.erpnext.agency_connection import (
    AGENCY_READ_OPERATION,
    APPROVED_CRM_SETTINGS,
    CONNECTION_FACTS_PATH,
    AgencyConnectionSpec,
    AgencyConnectionSpecError,
    AgencyConnectionStatus,
    LOOPBACK_HOSTS,
    _AgencyConnectionClient,
    _connection_authorizer,
    agency_connection_spec_from_settings,
    describe_connection,
    verify_agency_connection,
)
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
USER = "finplat-agency@agency.example.test"
EXPECTED = {
    "frappe": "16.65.0",
    "erpnext": "16.63.0",
    "crm": "16.8.0",
    "finance_platform_staging": "0.6.0",
}


def spec(
    base_url: str = "https://agency.example.test",
    *,
    allow_loopback_http: bool = False,
    integration_user: str = USER,
    company: str = AGENCY,
) -> AgencyConnectionSpec:
    return AgencyConnectionSpec(
        base_url=base_url,
        integration_user=integration_user,
        company=company,
        api_key=SecretStr("integration-key"),
        api_secret=SecretStr("integration-secret"),
        expected_versions=EXPECTED,
        allow_loopback_http=allow_loopback_http,
    )


class FakeAgencySite:
    """The routes the verification reads, with one failure switch per way a Site can answer."""

    def __init__(
        self,
        *,
        identity: str = USER,
        app_versions: dict[str, str] | None = None,
        extension_version: str = "0.6.0",
        connection_facts_user: str | None = None,
        permissions: dict[tuple[str, str], bool] | None = None,
        company: str | None = AGENCY,
        company_forbidden: bool = False,
        native_gate: int = 0,
        crm_settings: dict[str, Any] | None = None,
        auth_reject: bool = False,
        facts_forbidden: bool = False,
        facts_missing: bool = False,
        extension_missing: bool = False,
        timeout: bool = False,
    ) -> None:
        self.identity = identity
        self.app_versions = dict(EXPECTED) if app_versions is None else app_versions
        self.extension_version = extension_version
        self.connection_facts_user = connection_facts_user
        self.permissions = {
            ("Customer", "read"): True,
            ("Customer", "write"): True,
            ("CRM Deal", "read"): True,
        } if permissions is None else permissions
        self.company = company
        self.company_forbidden = company_forbidden
        self.native_gate = native_gate
        self.crm_settings = dict(
            {"enabled": 1, "create_customer_on_status_change": 0,
             "is_erpnext_in_different_site": 0, "erpnext_company": AGENCY}
            if crm_settings is None else crm_settings
        )
        self.auth_reject = auth_reject
        self.facts_forbidden = facts_forbidden
        self.facts_missing = facts_missing
        self.extension_missing = extension_missing
        self.timeout = timeout
        #: Every handle() invocation, including the ones that raised a timeout.
        self.attempts = 0
        #: Every request the verification sent, as (method, path, has_token_header).
        self.requests: list[tuple[str, str, bool]] = []

    # -- wiring ----------------------------------------------------------
    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url="https://agency.example.test",
            transport=httpx.MockTransport(self.handle),
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.attempts += 1
        if self.timeout:
            raise httpx.TimeoutException("the Agency Site did not answer in time")
        method = request.method
        path = unquote(str(request.url.path))
        authorized = str(request.headers.get("Authorization", "")).startswith("token ")
        self.requests.append((method, path, authorized))
        if self.auth_reject:
            return httpx.Response(401, json={"exc_type": "AuthenticationError"})
        if path == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": self.identity})
        if path == "/api/method/frappe.utils.change_log.get_versions":
            return httpx.Response(
                200,
                json={
                    "message": {
                        app: {"title": app, "version": version}
                        for app, version in self.app_versions.items()
                    }
                },
            )
        if path == "/api/method/finance_platform_staging.api.version":
            if self.extension_missing:
                return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
            return httpx.Response(
                200, json={"message": {"app": "finance_platform_staging", "version": self.extension_version}}
            )
        if path == CONNECTION_FACTS_PATH:
            if self.facts_missing:
                return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
            if self.facts_forbidden:
                return httpx.Response(403, json={"exc_type": "PermissionError"})
            return httpx.Response(
                200,
                json={
                    "message": {
                        "user": self.connection_facts_user or self.identity,
                        "permissions": {
                            "Customer": {
                                "read": self.permissions[("Customer", "read")],
                                "write": self.permissions[("Customer", "write")],
                            },
                            "CRM Deal": {"read": self.permissions[("CRM Deal", "read")]},
                        },
                    }
                },
            )
        if path.startswith("/api/resource/Company/"):
            if self.company_forbidden:
                return httpx.Response(403, json={"exc_type": "PermissionError"})
            if self.company is None or path != f"/api/resource/Company/{self.company}":
                return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
            return httpx.Response(
                200, json={"data": {"name": self.company, "abbr": "ASL"}}
            )
        if path == "/api/resource/CRM Settings/CRM Settings":
            return httpx.Response(
                200,
                json={"data": {"enable_frappe_crm_data_synchronization": self.native_gate}},
            )
        if path == "/api/resource/ERPNext CRM Settings/ERPNext CRM Settings":
            return httpx.Response(200, json={"data": dict(self.crm_settings)})
        return httpx.Response(404, json={"exc_type": "DoesNotExistError"})


def verify(site: FakeAgencySite, connection_spec: AgencyConnectionSpec | None = None) -> Any:
    connection_spec = connection_spec or spec()
    client = _AgencyConnectionClient(
        connection_spec.base_url,
        api_key=connection_spec.api_key,
        api_secret=connection_spec.api_secret,
        client=site.client(),
        authorizer=_connection_authorizer(connection_spec),
    )
    return verify_agency_connection(connection_spec, client=client)


# -- configuration, before any request --------------------------------------------


@pytest.mark.parametrize(
    ("url", "loopback"),
    [
        ("http://agency.example.test", False),
        ("http://agency.example.test", True),
        ("ftp://agency.example.test", False),
        ("https://agency.example.test/path", False),
        ("https://user:secret@agency.example.test", False),
        ("https://agency.example.test?q=1", False),
        ("", False),
    ],
)
def test_the_connection_refuses_unsafe_or_malformed_agency_urls(url: str, loopback: bool) -> None:
    with pytest.raises(AgencyConnectionSpecError) as refusal:
        spec(url, allow_loopback_http=loopback)
    assert str(refusal.value).strip()


def test_loopback_http_is_permitted_only_when_explicitly_configured() -> None:
    loopback = spec("http://127.0.0.1:8000", allow_loopback_http=True)
    assert loopback.base_url == "http://127.0.0.1:8000"
    parsed_host = loopback.base_url.split("//", 1)[1].split(":")[0]
    assert parsed_host in LOOPBACK_HOSTS
    with pytest.raises(AgencyConnectionSpecError):
        spec("http://127.0.0.1:8000")


def test_the_spec_and_its_report_never_carry_a_credential() -> None:
    connection = spec()
    assert "integration-key" not in repr(connection)
    assert "integration-secret" not in repr(connection)
    verification = verify(FakeAgencySite())
    report = json.dumps(verification.as_dict())
    assert "integration-key" not in report
    assert "integration-secret" not in report


def test_describe_connection_reports_configuration_without_contacting_the_site() -> None:
    unconfigured = describe_connection(None)
    assert unconfigured.status is AgencyConnectionStatus.NOT_CONFIGURED
    assert not unconfigured.connected
    configured = describe_connection(spec())
    assert configured.status is AgencyConnectionStatus.CONFIGURED_NOT_VERIFIED
    assert not configured.connected


def test_the_spec_builder_from_settings_requires_the_integration_user() -> None:
    class Section:
        base_url = "https://agency.example.test"
        api_key = SecretStr("k")
        api_secret = SecretStr("s")
        company = AGENCY
        integration_user = None

    class Settings:
        agency_frappe = Section()

    with pytest.raises(AgencyConnectionSpecError, match="integration user"):
        agency_connection_spec_from_settings(Settings(), EXPECTED)
    Section.integration_user = USER
    built = agency_connection_spec_from_settings(Settings(), EXPECTED)
    assert built.integration_user == USER


# -- the agency credential's one authoritative source --------------------------------


class StubOpenBao:
    """The platform's OpenBao reader, scripted for exactly one path."""

    def __init__(self, values: dict[str, str] | None = None, exc: Exception | None = None) -> None:
        from finance_platform.integrations.openbao.client import SecretRecord

        self.record = (
            SecretRecord(
                path="platform/agency-frappe",
                version=4,
                values={key: SecretStr(value) for key, value in (values or {}).items()},
            )
            if values is not None
            else None
        )
        self.exc = exc
        self.paths: list[str] = []

    def read_kv(self, path: str):
        self.paths.append(path)
        if self.exc is not None:
            raise self.exc
        assert self.record is not None
        return self.record


AGENCY_PAIR = {"api_key": "agency-key", "api_secret": "agency-secret"}


def resolve(
    *,
    secret_path: str | None = None,
    api_key: str | None = None,
    api_secret: str | None = None,
    reader: object | None = None,
):
    from finance_platform.integrations.erpnext.agency_connection import (
        resolve_agency_credentials,
    )

    return resolve_agency_credentials(
        secret_path=secret_path,
        api_key=SecretStr(api_key) if api_key else None,
        api_secret=SecretStr(api_secret) if api_secret else None,
        reader=reader,
    )


def test_the_agency_credential_resolves_from_the_configured_openbao_path() -> None:
    reader = StubOpenBao(dict(AGENCY_PAIR))
    pair = resolve(secret_path="platform/agency-frappe", reader=reader)
    assert pair.api_key.get_secret_value() == "agency-key"
    assert pair.api_secret.get_secret_value() == "agency-secret"
    assert pair.source == "openbao:platform/agency-frappe"
    # The reader was asked for exactly the configured path, through the platform's own client.
    assert reader.paths == ["platform/agency-frappe"]


def test_a_secret_path_without_a_reader_is_a_refusal_not_a_fallback() -> None:
    with pytest.raises(AgencyConnectionSpecError, match="no OpenBao client"):
        resolve(secret_path="platform/agency-frappe", reader=None)


def test_a_missing_secret_at_the_configured_path_is_a_refusal() -> None:
    from finance_platform.integrations.base import PermanentError

    with pytest.raises(AgencyConnectionSpecError, match="could not be read from OpenBao"):
        resolve(secret_path="platform/agency-frappe", reader=StubOpenBao(exc=PermanentError("openbao", "read secret", "permission denied")))


def test_an_unreachable_openbao_is_a_refusal() -> None:
    from finance_platform.integrations.base import TransientError

    with pytest.raises(AgencyConnectionSpecError, match="could not be read from OpenBao"):
        resolve(secret_path="platform/agency-frappe", reader=StubOpenBao(exc=TransientError("openbao", "read secret", "connection refused")))


def test_a_secret_missing_one_field_is_a_refusal() -> None:
    with pytest.raises(AgencyConnectionSpecError, match="does not hold api_secret"):
        resolve(secret_path="platform/agency-frappe", reader=StubOpenBao({"api_key": "k"}))
    with pytest.raises(AgencyConnectionSpecError, match="does not hold api_key"):
        resolve(secret_path="platform/agency-frappe", reader=StubOpenBao({"api_secret": "s"}))


def test_an_empty_credential_value_is_a_refusal() -> None:
    with pytest.raises(AgencyConnectionSpecError, match="holds an empty api_secret"):
        resolve(secret_path="platform/agency-frappe", reader=StubOpenBao({"api_key": "k", "api_secret": "   "}))


def test_a_secret_path_and_a_direct_pair_together_are_refused() -> None:
    with pytest.raises(AgencyConnectionSpecError, match="exactly one authoritative source"):
        resolve(
            secret_path="platform/agency-frappe",
            api_key="k",
            api_secret="s",
            reader=StubOpenBao(dict(AGENCY_PAIR)),
        )


def test_a_partial_direct_pair_is_a_refusal() -> None:
    with pytest.raises(AgencyConnectionSpecError, match="no api_secret"):
        resolve(api_key="k")
    with pytest.raises(AgencyConnectionSpecError, match="no api_key"):
        resolve(api_secret="s")


def test_a_complete_direct_pair_resolves_from_the_settings() -> None:
    pair = resolve(api_key="direct-key", api_secret="direct-secret")
    assert pair.api_key.get_secret_value() == "direct-key"
    assert pair.source == "settings"


def test_no_credential_source_at_all_is_a_refusal() -> None:
    with pytest.raises(AgencyConnectionSpecError, match="holds no credential"):
        resolve()


def test_the_resolved_pair_never_prints_its_values() -> None:
    pair = resolve(secret_path="platform/agency-frappe", reader=StubOpenBao(dict(AGENCY_PAIR)))
    assert "agency-key" not in repr(pair)
    assert "agency-secret" not in repr(pair)
    assert repr(pair) == "AgencyCredentialPair(source='openbao:platform/agency-frappe')"


def test_the_spec_builder_resolves_the_agency_secret_path_through_openbao() -> None:
    class Section:
        base_url = "https://agency.example.test"
        secret_path = "platform/agency-frappe"
        api_key = None
        api_secret = None
        company = AGENCY
        integration_user = USER

    class Settings:
        agency_frappe = Section()

    reader = StubOpenBao(dict(AGENCY_PAIR))
    built = agency_connection_spec_from_settings(Settings(), EXPECTED, reader=reader)
    # The built spec carries the pair that came from OpenBao, not empty direct settings.
    assert built.api_key.get_secret_value() == "agency-key"
    assert reader.paths == ["platform/agency-frappe"]


# -- the verified connection -------------------------------------------------------


def test_a_successful_connection_is_verified_with_every_check() -> None:
    site = FakeAgencySite()
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.CONNECTED, verification.as_dict()
    assert verification.connected
    assert verification.identity == USER
    assert verification.company == AGENCY
    assert verification.native_gate_closed is True
    assert dict(verification.app_versions) == EXPECTED
    names = [check.name for check in verification.checks]
    assert names == [
        "identity",
        "versions",
        "extension",
        "integration authority",
        "company",
        "native gate",
        "crm settings",
    ]
    assert all(check.ok for check in verification.checks)


def test_every_request_is_an_authenticated_read_only_get() -> None:
    site = FakeAgencySite()
    verify(site)
    assert site.requests
    assert all(method == "GET" for method, _path, _token in site.requests)
    assert all(token for _method, _path, token in site.requests)
    # The origin claim was never touched: a mutating endpoint is not a health check.
    assert all("claim_origin" not in path for _method, path, _token in site.requests)


def test_a_connection_over_loopback_http_is_verified_when_explicitly_configured() -> None:
    site = FakeAgencySite()
    loopback_spec = spec("http://127.0.0.1:8000", allow_loopback_http=True)
    client = _AgencyConnectionClient(
        loopback_spec.base_url,
        api_key=loopback_spec.api_key,
        api_secret=loopback_spec.api_secret,
        client=site.client(),
        authorizer=_connection_authorizer(loopback_spec),
    )
    verification = verify_agency_connection(loopback_spec, client=client)
    assert verification.status is AgencyConnectionStatus.CONNECTED


# -- authentication and authorization ----------------------------------------------


def test_invalid_credentials_fail_as_authentication_failed() -> None:
    site = FakeAgencySite(auth_reject=True)
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.AUTHENTICATION_FAILED
    assert verification.checks[0].name == "identity"
    # An authentication failure is permanent: exactly one request, no retry as transient.
    assert len(site.requests) == 1


def test_a_credential_outside_the_site_allowlist_fails_as_authorization() -> None:
    site = FakeAgencySite(facts_forbidden=True)
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.AUTHORIZATION_FAILED
    assert "integration" in verification.checks[0].detail


def test_insufficient_permission_fails_as_authorization() -> None:
    site = FakeAgencySite(permissions={("Customer", "read"): True, ("Customer", "write"): False,
                                       ("CRM Deal", "read"): True})
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.AUTHORIZATION_FAILED
    assert "Customer.write" in verification.checks[0].detail


def test_a_forbidden_company_read_fails_as_authorization() -> None:
    site = FakeAgencySite(company_forbidden=True)
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.AUTHORIZATION_FAILED


# -- identity, versions and configuration ------------------------------------------


def test_the_wrong_site_identity_fails_as_a_configuration_mismatch() -> None:
    site = FakeAgencySite(identity="sales@agency.example.test")
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH
    assert verification.identity == "sales@agency.example.test"
    assert "designated integration user" in verification.checks[0].detail


def test_a_wrong_app_version_fails_as_incompatible() -> None:
    site = FakeAgencySite(app_versions={**EXPECTED, "frappe": "16.61.0"})
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.INCOMPATIBLE_VERSION
    assert "16.65.0" in verification.checks[0].detail


def test_a_missing_required_app_fails_as_incompatible() -> None:
    site = FakeAgencySite(app_versions={k: v for k, v in EXPECTED.items() if k != "crm"})
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.INCOMPATIBLE_VERSION
    assert "crm" in verification.checks[0].detail


def test_a_wrong_extension_version_fails_as_incompatible() -> None:
    site = FakeAgencySite(extension_version="0.5.0")
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.INCOMPATIBLE_VERSION
    assert "0.6.0" in verification.checks[0].detail


def test_a_missing_extension_fails_as_incompatible() -> None:
    site = FakeAgencySite(extension_missing=True)
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.INCOMPATIBLE_VERSION


def test_a_missing_company_fails_as_a_configuration_mismatch() -> None:
    site = FakeAgencySite(company=None)
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH
    assert "does not exist" in verification.checks[0].detail


def test_an_open_native_customer_creation_gate_fails_as_a_mismatch() -> None:
    site = FakeAgencySite(native_gate=1)
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH
    assert "gate" in verification.checks[0].detail
    assert verification.native_gate_closed is None


def test_wrong_crm_integration_settings_fail_as_a_mismatch() -> None:
    site = FakeAgencySite(crm_settings={"enabled": 1, "create_customer_on_status_change": 1,
                                        "is_erpnext_in_different_site": 0, "erpnext_company": AGENCY})
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH
    assert "create_customer_on_status_change" in verification.checks[0].detail


def test_the_wrong_company_in_crm_settings_fails_as_a_mismatch() -> None:
    site = FakeAgencySite(crm_settings={"enabled": 1, "create_customer_on_status_change": 0,
                                        "is_erpnext_in_different_site": 0,
                                        "erpnext_company": "Some Other Company"})
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH
    assert "erpnext_company" in verification.checks[0].detail


def test_a_missing_connection_facts_endpoint_fails_as_a_mismatch() -> None:
    site = FakeAgencySite(facts_missing=True)
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH


def test_a_connection_facts_answer_naming_another_user_fails_as_a_mismatch() -> None:
    site = FakeAgencySite(connection_facts_user="someone-else@agency.example.test")
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH
    assert "someone-else" in verification.checks[0].detail


# -- transport failures --------------------------------------------------------------


def test_a_timeout_fails_as_unreachable() -> None:
    site = FakeAgencySite(timeout=True)
    verification = verify(site)
    assert verification.status is AgencyConnectionStatus.UNREACHABLE


def test_a_transient_failure_is_retried_only_within_the_bounded_policy() -> None:
    site = FakeAgencySite(timeout=True)
    client = _AgencyConnectionClient(
        spec().base_url,
        api_key=spec().api_key,
        api_secret=spec().api_secret,
        client=site.client(),
        authorizer=_connection_authorizer(spec()),
        sleep=lambda _seconds: None,
    )
    with pytest.raises(Exception):  # noqa: BLE001 - the retry policy exhausts and raises
        client.request("GET", "/api/method/frappe.auth.get_logged_user")
    # The bounded policy made three attempts: no more, no retry-forever.
    assert site.attempts == 3


# -- the boundary the client itself enforces -----------------------------------------


def test_the_connection_client_is_read_only_by_construction() -> None:
    connection = spec()
    client = _AgencyConnectionClient(
        connection.base_url,
        api_key=connection.api_key,
        api_secret=connection.api_secret,
        client=FakeAgencySite().client(),
        authorizer=_connection_authorizer(connection),
    )
    with pytest.raises(AgencyConnectionSpecError, match="read-only"):
        client.request("POST", CONNECTION_FACTS_PATH, json={})


def test_the_connection_client_uses_the_agency_read_operation() -> None:
    assert AGENCY_READ_OPERATION == "agency_erpnext.read_document"


def test_the_agency_connection_cannot_be_reported_connected_on_partial_answers() -> None:
    # One wrong value anywhere keeps the status honest: CONNECTED is all-checks or nothing.
    site = FakeAgencySite(native_gate=1)
    verification = verify(site)
    assert verification.status is not AgencyConnectionStatus.CONNECTED
    assert typing.cast(Any, APPROVED_CRM_SETTINGS)["enabled"] == 1
