"""The field capability probe distinguishes metadata absence from failed probes.

Frappe 16 validates requested list fields against DocType metadata before SQL execution. An absent
field raises DataError (HTTP 417); everything else, including a physical MariaDB 1054 schema error,
must propagate because it does not prove that the field is absent from metadata.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from finance_platform.integrations.base import (
    AuthenticationError,
    ForbiddenError,
    MalformedResponse,
    NotFoundError,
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


def frappe_metadata_missing_field_response(
    fieldname: str,
    *,
    include_exception: bool = False,
    message: str | None = None,
) -> httpx.Response:
    """The v1 error envelope built by report_error() and _make_logs_v1() in Frappe 16."""
    error_message = message if message is not None else f"Field not permitted in query: {fieldname}"
    message_log_entry: dict[str, Any] = {
        "message": error_message,
        "title": "Message",
        "indicator": "red",
        "raise_exception": 1,
        "__frappe_exc_id": "capability-probe-regression",
    }
    body: dict[str, Any] = {
        "exc_type": "DataError",
        "_server_messages": json.dumps([json.dumps(message_log_entry)]),
    }
    if include_exception:
        # report_error() includes the final traceback line when disclosure is enabled.
        body["exception"] = f"frappe.exceptions.DataError: {error_message}"
    return httpx.Response(417, json=body)


def operational_error_response(exception: str) -> httpx.Response:
    return httpx.Response(
        500,
        json={"exc_type": "OperationalError", "exception": exception},
    )


def test_a_successful_probe_reports_support():
    assert transport(site()).supports_field(CUSTOMER, "platform_operation_key") is True


@pytest.mark.parametrize("include_exception", [False, True])
def test_a_real_frappe_16_metadata_missing_field_response_is_read_as_unsupported(
    include_exception: bool,
):
    fake = site()
    answering(
        fake,
        frappe_metadata_missing_field_response(
            "crm_deal", include_exception=include_exception
        ),
    )

    assert transport(fake).supports_field("Customer", "crm_deal") is False
    probe = _probe_requests(fake)[0]
    assert json.loads(probe[2]["fields"]) == ["name", "crm_deal"]


def test_a_metadata_error_naming_a_different_field_propagates():
    fake = site()
    answering(fake, frappe_metadata_missing_field_response("another_field"))

    with pytest.raises(PermanentError) as raised:
        transport(fake).supports_field(CUSTOMER, "crm_deal")
    assert type(raised.value) is PermanentError


def test_an_unrelated_frappe_data_error_propagates():
    fake = site()
    answering(
        fake,
        frappe_metadata_missing_field_response(
            "crm_deal", message="Invalid filter expression"
        ),
    )

    with pytest.raises(PermanentError) as raised:
        transport(fake).supports_field(CUSTOMER, "crm_deal")
    assert type(raised.value) is PermanentError


@pytest.mark.parametrize(
    "message",
    [
        "Unknown column 'tabCustomer.platform_operation_key' in 'field list'",
        "1054",
    ],
)
def test_a_403_containing_database_error_text_still_propagates_as_forbidden(message: str):
    fake = site()
    answering(
        fake,
        httpx.Response(403, json={"exc_type": "PermissionError", "exception": message}),
    )

    with pytest.raises(ForbiddenError) as raised:
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")
    assert type(raised.value) is ForbiddenError


def test_a_422_containing_unknown_column_still_propagates_as_permanent():
    fake = site()
    answering(
        fake,
        httpx.Response(
            422,
            json={
                "exc_type": "ValidationError",
                "exception": "Unknown column 'tabCustomer.platform_operation_key' in 'field list'",
            },
        ),
    )

    with pytest.raises(PermanentError) as raised:
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")
    assert type(raised.value) is PermanentError


def test_a_refused_credential_propagates_instead_of_reading_as_unsupported():
    fake = site()
    answering(fake, httpx.Response(401, json={"exc_type": "AuthenticationError"}))
    with pytest.raises(AuthenticationError) as raised:
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")
    assert type(raised.value) is AuthenticationError


def test_a_permission_refusal_propagates_instead_of_reading_as_unsupported():
    fake = site()
    answering(
        fake,
        httpx.Response(403, json={"exc_type": "PermissionError", "exception": "no permission"}),
    )
    with pytest.raises(ForbiddenError) as raised:
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")
    assert type(raised.value) is ForbiddenError


def test_a_transient_failure_propagates_instead_of_reading_as_unsupported():
    fake = site()
    fake.timeout = True
    with pytest.raises(TransientError) as raised:
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")
    assert type(raised.value) is TransientError


def test_a_malformed_answer_propagates_instead_of_reading_as_unsupported():
    fake = site()
    answering(fake, httpx.Response(200, json={"data": "not a list"}))
    with pytest.raises(MalformedResponse) as raised:
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")
    assert type(raised.value) is MalformedResponse


def test_an_operational_error_without_1054_propagates_as_transient():
    fake = site()
    answering(fake, operational_error_response("OperationalError: deadlock detected"))

    with pytest.raises(TransientError) as raised:
        transport(fake).supports_field(CUSTOMER, "crm_deal")
    assert type(raised.value) is TransientError


def test_a_physical_column_1054_for_the_requested_column_is_not_metadata_absence():
    """MariaDB knows the DocType field; a missing physical column is a schema failure."""
    fake = site()
    answering(
        fake,
        operational_error_response(
            '(1054, "Unknown column \'tabCustomer.crm_deal\' in \'field list\'")'
        ),
    )

    with pytest.raises(TransientError) as raised:
        transport(fake).supports_field(CUSTOMER, "crm_deal")
    assert type(raised.value) is TransientError


@pytest.mark.parametrize(
    "column",
    ["tabSupplier.crm_deal", "tabCustomer.another_field"],
)
def test_a_physical_column_1054_for_another_table_or_field_propagates(column: str):
    fake = site()
    answering(
        fake,
        operational_error_response(
            f'(1054, "Unknown column \'{column}\' in \'field list\'")'
        ),
    )

    with pytest.raises(TransientError) as raised:
        transport(fake).supports_field(CUSTOMER, "crm_deal")
    assert type(raised.value) is TransientError


def test_a_missing_doctype_propagates_as_not_found():
    fake = site()
    fake.missing.add(CUSTOMER)

    with pytest.raises(NotFoundError) as raised:
        transport(fake).supports_field(CUSTOMER, "platform_operation_key")
    assert type(raised.value) is NotFoundError


def _probe_requests(fake: FakeFrappeSite) -> list[Any]:
    return [request for request in fake.requests if request[1] == "/api/resource/Customer"]
