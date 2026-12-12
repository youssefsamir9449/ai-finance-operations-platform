"""The field capability probe answers three ways, not two.

`supports_field` is how the adapters ask a Site whether it carries a custom field. It used to answer
False for every permanent failure, which made a refused credential, a permission refusal, a malformed
answer and a genuinely missing field indistinguishable - and callers act on False by working without the
field. A probe that could not be taken is not evidence that the field is absent, so only the Site's own
missing-column answer may produce False; everything else propagates.

The Site is the fake in `tests/frappe_fake.py`. The missing-column answer is what the pinned Frappe 16
source produces for a query that names a field the DocType does not have: the query reaches MariaDB,
which answers with error 1054, and Frappe returns that as an OperationalError (a 5xx).
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from finance_platform.integrations.base import (
    AuthenticationError,
    ForbiddenError,
    MalformedResponse,
    PermanentError,
    TransientError,
)
from finance_platform.integrations.erpnext.agency import AgencySiteTransport
from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

SITE = "https://agency.frappe.test"
AGENCY = "Agency Studio LLC"
DOCTYPES = ("Customer",)
CUSTOMER = "Customer"


def site() -> FakeFrappeSite:
    fake = FakeFrappeSite()
    for doctype in DOCTYPES:
        fake.rows.setdefault(doctype, [{"name": "CUST-0001", "customer_name": "Acme"}])
    return fake


def transport(fake: FakeFrappeSite) -> AgencySiteTransport:
    return AgencySiteTransport(
        SITE,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=AgencyAuthorizer(AgencyContext(actor=agency_actor(), site=SITE, company=AGENCY)),
    )


def answering(fake: FakeFrappeSite, response: httpx.Response) -> None:
    fake.overrides["/api/resource/Customer"] = lambda _request: response


def test_a_successful_probe_reports_support():
    assert transport(site()).supports_field(CUSTOMER, "platform_operation_key") is True


def test_a_missing_column_answer_is_the_only_answer_read_as_unsupported():
    """Frappe's own signal: MariaDB 1054, returned as an OperationalError."""
    fake = site()
    answering(
        fake,
        httpx.Response(
            500,
            json={
                "exc_type": "OperationalError",
                "exception": "(1054, \"Unknown column 'tabCustomer.platform_operation_key' in 'field list'\")",
            },
        ),
    )

    assert transport(fake).supports_field(CUSTOMER, "platform_operation_key") is False


def test_a_refused_credential_propagates_instead_of_reading_as_unsupported():
    fake = site()
    answering(fake, httpx.Response(401, json={"exc_type": "AuthenticationError"}))
    with pytest.raises(AuthenticationError):
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")


def test_a_permission_refusal_propagates_instead_of_reading_as_unsupported():
    fake = site()
    answering(
        fake,
        httpx.Response(403, json={"exc_type": "PermissionError", "exception": "no permission"}),
    )
    with pytest.raises(ForbiddenError):
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")


def test_a_transient_failure_propagates_instead_of_reading_as_unsupported():
    fake = site()
    fake.timeout = True
    with pytest.raises(TransientError):
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")


def test_a_malformed_answer_propagates_instead_of_reading_as_unsupported():
    fake = site()
    answering(fake, httpx.Response(200, json={"data": "not a list"}))
    with pytest.raises(MalformedResponse):
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")


def test_an_unrecognized_permanent_failure_propagates():
    fake = site()
    answering(
        fake,
        httpx.Response(422, json={"exc_type": "ValidationError", "exception": "field type mismatch"}),
    )
    with pytest.raises(PermanentError) as raised:
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")
    assert not isinstance(raised.value, (AuthenticationError, ForbiddenError, MalformedResponse))


def test_a_missing_doctype_is_not_read_as_a_missing_field():
    """A 404 is the DocType, not the field, and the caller must not treat it as "work without it"."""
    fake = site()
    fake.missing.add(CUSTOMER)
    with pytest.raises(Exception) as raised:
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")
    assert not isinstance(raised.value, bool)


def _probe_requests(fake: FakeFrappeSite) -> list[Any]:
    return [request for request in fake.requests if request[1] == "/api/resource/Customer"]
