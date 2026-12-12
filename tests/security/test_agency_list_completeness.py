"""Contract tests for agency complete reads.

These tests prove the platform issues one named Site request and validates its response. The fake
endpoint deliberately does not simulate InnoDB snapshots, concurrent transactions or Frappe
permissions; those require the live Site integration gate and are not proven by this module.
"""

from __future__ import annotations

from typing import Any, Sequence

import httpx
import pytest

from finance_platform.integrations.erpnext.agency import (
    AGENCY_COMPLETE_READ_PATH,
    AGENCY_LIST_MAX_ROWS,
    PROJECT,
    AgencyErpNext,
    AgencyRequestRefused,
    AgencySiteTransport,
    ResultIncomplete,
)
from finance_platform.integrations.erpnext.completeness import read_complete
from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
OTHER_COMPANY = "Other Company LLC"
SITE_A = "https://agency-a.frappe.test"


class StaticReader:
    """A response double for validating the platform-side envelope checks only."""

    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def complete_documents(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str],
        max_rows: int,
        page_size: int,
        operation: str,
    ) -> Any:
        self.calls.append(
            {
                "doctype": doctype,
                "filters": [list(row) for row in filters],
                "fields": list(fields),
                "max_rows": max_rows,
                "page_size": page_size,
                "operation": operation,
            }
        )
        if self.error:
            raise self.error
        return self.result


def rows(*names: str, **extra: Any) -> list[dict[str, Any]]:
    return [{"name": name, "company": AGENCY, **extra} for name in names]


def read(reader: StaticReader, *, fields: Sequence[str] = ("name", "company")):
    return read_complete(
        reader,
        doctype=PROJECT,
        filters=[["company", "=", AGENCY]],
        fields=list(fields),
        operation="list Project",
        max_rows=AGENCY_LIST_MAX_ROWS,
    )


def _transport(fake: FakeFrappeSite) -> AgencySiteTransport:
    return AgencySiteTransport(
        SITE_A,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=AgencyAuthorizer(
            AgencyContext(actor=agency_actor(), site=SITE_A, company=AGENCY)
        ),
    )


def _client(fake: FakeFrappeSite) -> AgencyErpNext:
    bound = _transport(fake)
    return AgencyErpNext(
        bound,
        company=AGENCY,
        site=SITE_A,
        actor=agency_actor(),
        authorizer=bound.authorizer,
    )


# -- one Site-side operation, never a multi-request count/page walk --------
def test_a_complete_result_uses_exactly_one_named_site_operation():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = rows("PROJ-0001", "PROJ-0002", "PROJ-0003")

    result = _client(fake).list_complete(PROJECT, [])

    assert [row["name"] for row in result] == ["PROJ-0001", "PROJ-0002", "PROJ-0003"]
    assert len(fake.requests) == 1
    method, path, params, payload = fake.requests[0]
    assert method == "POST"
    assert path == AGENCY_COMPLETE_READ_PATH
    assert params == {}
    assert payload["filters"] == [["company", "=", AGENCY]]
    assert payload["fields"] == ["name", "company"]
    assert payload["max_rows"] == AGENCY_LIST_MAX_ROWS
    assert not any(path.endswith("/count") or path.startswith("/api/resource/") for path in fake.paths())


def test_the_site_result_is_returned_in_the_deterministic_order_requested():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = rows("PROJ-0003", "PROJ-0001", "PROJ-0002")

    result = _client(fake).list_complete(PROJECT, [])

    assert [row["name"] for row in result] == ["PROJ-0001", "PROJ-0002", "PROJ-0003"]


def test_a_missing_snapshot_attestation_is_refused():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = rows("PROJ-0001")
    fake.overrides[AGENCY_COMPLETE_READ_PATH] = lambda _request: httpx.Response(
        200,
        json={
            "message": {
                "doctype": PROJECT,
                "company": AGENCY,
                "rows": rows("PROJ-0001"),
                "snapshot": "unverified",
            }
        },
    )

    with pytest.raises(Exception, match="snapshot"):
        _client(fake).list_complete(PROJECT, [])


def test_a_site_without_the_named_endpoint_fails_closed_without_a_legacy_fallback():
    fake = FakeFrappeSite()
    fake.overrides[AGENCY_COMPLETE_READ_PATH] = lambda _request: httpx.Response(
        404, json={"exc_type": "NotFound", "exception": "missing"}
    )

    with pytest.raises(AgencyRequestRefused, match="no multi-request fallback"):
        _client(fake).list_complete(PROJECT, [])

    assert len(fake.requests) == 1
    assert fake.paths() == [AGENCY_COMPLETE_READ_PATH]


def test_a_non_company_scoped_complete_read_does_not_invent_a_company_field():
    fake = FakeFrappeSite()
    fake.rows["Customer"] = [{"name": "CUST-0001", "customer_name": "Acme"}]

    result = _client(fake).list_complete("Customer", [], fields=["name", "customer_name"])

    assert result == [{"name": "CUST-0001", "customer_name": "Acme"}]
    assert fake.requests[0][3]["company"] is None
    assert fake.requests[0][3]["fields"] == ["name", "customer_name"]


# -- transport boundary and Company isolation -----------------------------
def test_a_company_filter_is_added_and_the_returned_company_is_checked():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = [
        {"name": "PROJ-0001", "company": AGENCY},
        {"name": "PROJ-0002", "company": OTHER_COMPANY},
    ]

    result = _client(fake).list_complete(PROJECT, [])

    assert [row["name"] for row in result] == ["PROJ-0001"]
    assert fake.requests[0][3]["filters"] == [["company", "=", AGENCY]]


def test_the_site_answering_for_another_company_is_refused():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = rows("PROJ-0001")
    fake.overrides[AGENCY_COMPLETE_READ_PATH] = lambda _request: httpx.Response(
        200,
        json={
            "message": {
                "doctype": PROJECT,
                "company": AGENCY,
                "rows": [{"name": "PROJ-0001", "company": OTHER_COMPANY}],
                "snapshot": "mariadb-innodb-repeatable-read",
            }
        },
    )

    with pytest.raises(AgencyRequestRefused, match="Other Company LLC"):
        _client(fake).list_complete(PROJECT, [])


def test_a_duplicate_identity_from_the_site_is_refused():
    reader = StaticReader(rows("PROJ-0001", "PROJ-0001"))
    with pytest.raises(ResultIncomplete, match="duplicate"):
        read(reader)


def test_a_missing_identity_is_refused():
    reader = StaticReader([{"company": AGENCY}])
    with pytest.raises(ResultIncomplete, match="identity"):
        read(reader)


def test_a_missing_requested_field_is_refused():
    reader = StaticReader([{"name": "PROJ-0001"}])
    with pytest.raises(ResultIncomplete, match="missing requested fields"):
        read(reader)


def test_an_empty_complete_result_is_a_valid_empty_set():
    reader = StaticReader([])

    assert read(reader) == []
    assert len(reader.calls) == 1


def test_the_identity_field_must_be_requested_before_calling_the_site():
    reader = StaticReader([{"company": AGENCY}])

    with pytest.raises(ResultIncomplete, match="name identity field"):
        read_complete(
            reader,
            doctype=PROJECT,
            filters=[["company", "=", AGENCY]],
            fields=["company"],
            operation="list Project",
        )

    assert reader.calls == []


def test_exactly_500_rows_are_allowed():
    reader = StaticReader(rows(*(f"PROJ-{index:04d}" for index in range(500))))

    assert len(read(reader)) == 500


def test_a_site_response_without_the_expected_message_is_refused():
    fake = FakeFrappeSite()
    fake.overrides[AGENCY_COMPLETE_READ_PATH] = lambda _request: httpx.Response(
        200, json={"data": [{"name": "PROJ-0001", "company": AGENCY}]}
    )

    with pytest.raises(Exception, match="expected result object"):
        _client(fake).list_complete(PROJECT, [])


def test_a_site_response_without_a_row_list_is_refused():
    fake = FakeFrappeSite()
    fake.overrides[AGENCY_COMPLETE_READ_PATH] = lambda _request: httpx.Response(
        200,
        json={
            "message": {
                "doctype": PROJECT,
                "company": AGENCY,
                "snapshot": "mariadb-innodb-repeatable-read",
                "rows": None,
            }
        },
    )

    with pytest.raises(Exception, match="row list"):
        _client(fake).list_complete(PROJECT, [])


@pytest.mark.parametrize("result", [None, {}, "not rows", [None], ["PROJ-0001"]])
def test_malformed_complete_read_results_are_refused(result):
    with pytest.raises(ResultIncomplete):
        read(StaticReader(result))


def test_a_result_over_the_500_row_limit_is_refused_not_truncated():
    reader = StaticReader(rows(*(f"PROJ-{index:04d}" for index in range(501))))
    with pytest.raises(ResultIncomplete, match="500-row maximum"):
        read(reader)


def test_the_complete_reader_is_called_once_with_the_same_filters_and_fixed_limit():
    reader = StaticReader(rows("PROJ-0001"))
    assert [row["name"] for row in read(reader)] == ["PROJ-0001"]
    assert len(reader.calls) == 1
    assert reader.calls[0]["filters"] == [["company", "=", AGENCY]]
    assert reader.calls[0]["max_rows"] == 500
    assert reader.calls[0]["page_size"] == 100


@pytest.mark.parametrize("page_size", [0, -1, 101, True, "100"])
def test_invalid_page_sizes_are_refused_before_calling_the_site(page_size):
    reader = StaticReader(rows("PROJ-0001"))
    with pytest.raises(ResultIncomplete):
        read_complete(
            reader,
            doctype=PROJECT,
            filters=[["company", "=", AGENCY]],
            fields=["name", "company"],
            operation="list Project",
            page_size=page_size,
            max_rows=500,
        )
    assert reader.calls == []


def test_an_ordinary_page_remains_a_separate_non_complete_read():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = rows(*(f"PROJ-{index:04d}" for index in range(5)))

    page = _client(fake).list_page(PROJECT, [], fields=["name"], limit=2)

    assert [row["name"] for row in page] == ["PROJ-0000", "PROJ-0001"]
    assert [method for method, _path, _params, _payload in fake.requests] == ["GET"]
