"""Customer ERPNext credentials: resolved per customer, never shared, never leaked.

The model is the finding: there is no global customer credential, so the only way to reach a customer's
Site is through that customer's own binding and its own OpenBao reference. Every failure here is a
refusal, and no failure message carries a secret.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from finance_platform.domain.integration_mappings import (
    ErpNextSiteBinding,
    LegalEntity,
    MappingError,
)
from finance_platform.integrations.base import PermanentError
from finance_platform.integrations.erpnext.credentials import (
    CustomerCredentialError,
    assert_not_the_agency_credential,
    resolve_customer_credentials,
)
from finance_platform.integrations.openbao.client import SecretRecord

ENTITY = LegalEntity("ATL", "Acme Trading LLC", "AE", "USD")


class StubRegistry:
    def __init__(self, record=None) -> None:  # type: ignore[no-untyped-def]
        self.record = record

    def get(self, customer_id: str):  # type: ignore[no-untyped-def]
        if self.record is None or customer_id != self.record.customer_id:
            raise MappingError(f"no Site binding for customer {customer_id}")
        return self.record


class StubReader:
    def __init__(self, values: dict[str, str], *, version: int | None = 3) -> None:
        self.values = values
        self.version = version
        self.paths: list[str] = []

    def read_kv(self, path: str) -> SecretRecord:
        self.paths.append(path)
        return SecretRecord(
            path=path,
            version=self.version,
            values={key: SecretStr(value) for key, value in self.values.items()},
        )


def record(
    *, customer_id: str = "cust-a", secret_path: str = "customers/cust-a/erpnext"
):  # type: ignore[no-untyped-def]
    return SimpleNamespace(
        customer_id=customer_id,
        site=SimpleNamespace(
            site_name="acme.frappe.test",
            base_url="https://erp.example.test",
            secret_path=secret_path,
            legal_entities=(ENTITY,),
        ),
    )


GOOD = {"api_key": "customer-key", "api_secret": "customer-secret"}


# -- the binding ---------------------------------------------------------
def test_a_binding_without_its_own_secret_path_is_refused():
    with pytest.raises(MappingError):
        ErpNextSiteBinding(
            site_name="acme.frappe.test",
            base_url="https://erp.example.test",
            secret_path="",
            legal_entities=(ENTITY,),
            company_currency="USD",
        )


def test_a_binding_without_legal_entities_is_refused():
    with pytest.raises(MappingError):
        ErpNextSiteBinding(
            site_name="acme.frappe.test",
            base_url="https://erp.example.test",
            secret_path="customers/cust-a/erpnext",
            legal_entities=(),
            company_currency="USD",
        )


# -- resolution ----------------------------------------------------------
def test_a_customers_credentials_come_from_that_customers_own_path():
    reader = StubReader(GOOD)
    credentials = resolve_customer_credentials(StubRegistry(record()), reader, "cust-a")
    assert credentials.customer_id == "cust-a"
    assert credentials.base_url == "https://erp.example.test"
    assert credentials.api_key.get_secret_value() == "customer-key"
    assert reader.paths == ["customers/cust-a/erpnext"]


def test_a_missing_binding_is_a_refusal_not_a_default():
    with pytest.raises(CustomerCredentialError) as exc:
        resolve_customer_credentials(StubRegistry(None), StubReader(GOOD), "cust-a")
    assert "no ERPNext Site binding" in str(exc.value)


def test_a_missing_secret_path_is_a_refusal():
    with pytest.raises(CustomerCredentialError) as exc:
        resolve_customer_credentials(
            StubRegistry(record(secret_path="")), StubReader(GOOD), "cust-a"
        )
    assert "OpenBao secret reference" in str(exc.value)


def test_a_secret_without_a_field_is_a_refusal():
    with pytest.raises(CustomerCredentialError) as exc:
        resolve_customer_credentials(
            StubRegistry(record()), StubReader({"api_key": "k"}), "cust-a"
        )
    assert "api_secret" in str(exc.value)


def test_an_empty_credential_is_a_refusal():
    with pytest.raises(CustomerCredentialError):
        resolve_customer_credentials(
            StubRegistry(record()),
            StubReader({"api_key": "k", "api_secret": "   "}),
            "cust-a",
        )


def test_an_unreachable_secret_store_is_a_refusal():
    class Broken:
        def read_kv(self, path: str):  # type: ignore[no-untyped-def]
            raise PermanentError("openbao", "read secret", "connection refused")

    with pytest.raises(CustomerCredentialError) as exc:
        resolve_customer_credentials(StubRegistry(record()), Broken(), "cust-a")
    assert "could not be read" in str(exc.value)


def test_a_plain_http_site_is_refused_outside_local_development():
    record_ = record()
    record_.site.base_url = "http://erp.example.test"
    with pytest.raises(CustomerCredentialError) as exc:
        resolve_customer_credentials(StubRegistry(record_), StubReader(GOOD), "cust-a")
    assert "https" in str(exc.value)


# -- the Agency Site is not a customer destination -----------------------
def test_a_binding_that_names_the_agency_site_is_refused():
    record_ = record()
    record_.site.base_url = "https://agency.example.test"
    with pytest.raises(CustomerCredentialError) as exc:
        resolve_customer_credentials(
            StubRegistry(record_),
            StubReader(GOOD),
            "cust-a",
            agency_base_url="https://agency.example.test",
        )
    assert "Agency Site" in str(exc.value)
    assert "not a customer's accounting destination" in str(exc.value)


def test_the_agency_site_boundary_matches_scheme_case_and_trailing_slashes():
    record_ = record()
    record_.site.base_url = "https://Agency.Example.Test/"
    with pytest.raises(CustomerCredentialError):
        resolve_customer_credentials(
            StubRegistry(record_),
            StubReader(GOOD),
            "cust-a",
            agency_base_url="http://agency.example.test",
        )


def test_a_customer_site_that_is_not_the_agency_site_resolves_normally():
    credentials = resolve_customer_credentials(
        StubRegistry(record()),
        StubReader(GOOD),
        "cust-a",
        agency_base_url="https://agency.example.test",
    )
    assert credentials.base_url == "https://erp.example.test"


# -- separation and leakage ---------------------------------------------
def test_the_agency_credential_is_never_accepted_as_a_customer_credential():
    credentials = resolve_customer_credentials(StubRegistry(record()), StubReader(GOOD), "cust-a")
    with pytest.raises(CustomerCredentialError) as exc:
        assert_not_the_agency_credential(credentials, agency_api_key="customer-key")
    assert "must stay separate" in str(exc.value)
    # A distinct customer credential is fine.
    assert_not_the_agency_credential(credentials, agency_api_key="agency-key")


def test_no_failure_message_carries_a_secret():
    secret = "s3cr3t-value-that-must-not-appear"
    credentials = resolve_customer_credentials(
        StubRegistry(record()),
        StubReader({"api_key": secret, "api_secret": "another-secret"}),
        "cust-a",
    )
    # The resolved object never prints a credential.
    assert secret not in repr(credentials)
    assert secret not in str(credentials)
    # Neither does the refusal that compares it with the agency's own key.
    with pytest.raises(CustomerCredentialError) as exc:
        assert_not_the_agency_credential(credentials, agency_api_key=secret)
    assert secret not in str(exc.value)
    # A missing field's message names the field, never the value.
    with pytest.raises(CustomerCredentialError) as missing:
        resolve_customer_credentials(
            StubRegistry(record()), StubReader({"api_key": secret}), "cust-a"
        )
    assert secret not in str(missing.value)
