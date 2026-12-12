"""Contract tests for agency complete reads.

The platform tests prove the single named request and response contract. The instrumented Site-endpoint
tests execute the deployed function with a fake Frappe API to prove one get_list call, its 501-row
arguments and immediate overflow refusal. They do not execute Frappe, Redis, MariaDB or real permissions.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Sequence

import httpx
import pytest

from finance_platform.integrations.erpnext.agency import (
    AGENCY_COMPLETE_READ_PATH,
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
        operation: str,
    ) -> Any:
        self.calls.append(
            {
                "doctype": doctype,
                "filters": [list(row) for row in filters],
                "fields": list(fields),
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





class _PermissionEvaluationProbe:
    """Instrumented stand-in for one Frappe permission-condition evaluation."""

    def __init__(self) -> None:
        self.current = "permissions-v1"
        self.evaluations: list[str] = []

    def evaluate(self) -> None:
        self.evaluations.append(self.current)
        # Simulate cache invalidation or a concurrent permission update after this get_list call
        # has established its effective conditions. There must be no second page to reevaluate.
        self.current = "permissions-v2"


class _SiteDatabase:
    def __init__(
        self,
        *,
        db_type: str = "mariadb",
        isolation: str = "REPEATABLE-READ",
        autocommit: int = 0,
        in_transaction: int = 1,
        engine: str = "InnoDB",
    ) -> None:
        self.db_type = db_type
        self.isolation = isolation
        self.autocommit = autocommit
        self.in_transaction = in_transaction
        self.engine = engine
        self.queries: list[str] = []

    def sql(self, query, values=None, as_dict=False):  # type: ignore[no-untyped-def]
        self.queries.append(query)
        if "SHOW SESSION VARIABLES LIKE 'transaction_isolation'" in query:
            return [{"Variable_name": "transaction_isolation", "Value": self.isolation}]
        if "SELECT @@session.autocommit AS autocommit" in query:
            return [{"autocommit": self.autocommit}]
        if "SHOW SESSION STATUS LIKE 'In_transaction'" in query:
            return [{"Variable_name": "In_transaction", "Value": str(self.in_transaction)}]
        if "FROM information_schema.TABLES" in query:
            return [{"table_name": table, "engine": self.engine} for table in values]
        raise AssertionError(f"unexpected SQL in Site endpoint test: {query}")


class _SiteMeta:
    fields = {"name", "company", "project_name", "customer_name", "status"}

    def has_field(self, fieldname: str) -> bool:
        return fieldname in self.fields


class _SiteFrappeFake:
    class ValidationError(Exception):
        pass

    class PermissionError(Exception):
        pass

    def __init__(self, result: Any, *, database: _SiteDatabase | None = None) -> None:
        self.db = database or _SiteDatabase()
        self.conf = {"finance_platform_staging_agency_company": AGENCY}
        self.result = result
        self.list_calls: list[tuple[str, dict[str, Any]]] = []
        self.permission_probe = _PermissionEvaluationProbe()

    @staticmethod
    def whitelist(*, methods):  # type: ignore[no-untyped-def]
        return lambda function: function

    @staticmethod
    def throw(message: str, exception=None) -> None:  # type: ignore[no-untyped-def]
        raise (exception or _SiteFrappeFake.ValidationError)(message)

    @staticmethod
    def get_meta(_doctype: str) -> _SiteMeta:
        return _SiteMeta()

    def get_list(self, doctype: str, **kwargs):  # type: ignore[no-untyped-def]
        self.list_calls.append((doctype, dict(kwargs)))
        self.permission_probe.evaluate()
        return self.result


def _load_site_endpoint(
    monkeypatch,
    result: Any,
    *,
    database: _SiteDatabase | None = None,
):  # type: ignore[no-untyped-def]
    frappe = _SiteFrappeFake(result, database=database)
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    module_path = (
        Path(__file__).resolve().parents[2]
        / "deploy"
        / "site-extension"
        / "finance_platform_staging"
        / "agency_reads.py"
    )
    spec = importlib.util.spec_from_file_location("_agency_reads_contract_test", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "_agency_reads_contract_test", module)
    spec.loader.exec_module(module)
    return frappe, module


def _site_read(module):  # type: ignore[no-untyped-def]
    return module.complete_read(
        doctype=PROJECT,
        filters=[["company", "=", AGENCY]],
        fields=["name", "company"],
        company=AGENCY,
    )


@pytest.mark.parametrize("size", [0, 1, 499, 500])
def test_site_endpoint_accepts_the_complete_visible_set_through_500_rows(monkeypatch, size):
    result = [
        {"name": f"PROJ-{index:04d}", "company": AGENCY}
        for index in range(size)
    ]
    frappe, module = _load_site_endpoint(monkeypatch, result)

    response = _site_read(module)

    assert len(response["rows"]) == size
    assert response["read_consistency"] == "single-permission-aware-query"
    assert len(frappe.list_calls) == 1
    doctype, query = frappe.list_calls[0]
    assert doctype == PROJECT
    assert query == {
        "filters": [["company", "=", AGENCY]],
        "fields": ["name", "company"],
        "order_by": "name asc",
        "start": 0,
        "page_length": 501,
    }
    assert query.get("ignore_permissions", False) is False


@pytest.mark.parametrize("size", [501, 502])
def test_site_endpoint_refuses_501_or_more_rows_without_a_second_query(monkeypatch, size):
    result = [
        {"name": f"PROJ-{index:04d}", "company": AGENCY}
        for index in range(size)
    ]
    frappe, module = _load_site_endpoint(monkeypatch, result)

    with pytest.raises(frappe.ValidationError, match="exceeds the 500-row completeness maximum"):
        _site_read(module)

    assert len(frappe.list_calls) == 1
    assert frappe.list_calls[0][1]["start"] == 0
    assert frappe.list_calls[0][1]["page_length"] == 501


def test_site_endpoint_evaluates_permission_conditions_once_even_if_the_permission_source_changes(
    monkeypatch,
):
    result = [{"name": "PROJ-0001", "company": AGENCY}]
    frappe, module = _load_site_endpoint(monkeypatch, result)

    response = _site_read(module)

    assert response["rows"] == result
    assert frappe.permission_probe.evaluations == ["permissions-v1"]
    assert frappe.permission_probe.current == "permissions-v2"
    assert len(frappe.list_calls) == 1


def test_site_endpoint_refuses_a_row_without_company_attribution(monkeypatch):
    result = [{"name": "PROJ-0001"}]
    frappe, module = _load_site_endpoint(monkeypatch, result)

    with pytest.raises(frappe.PermissionError, match="outside the agency Company"):
        _site_read(module)

    assert len(frappe.list_calls) == 1


def test_site_endpoint_refuses_a_foreign_company_row(monkeypatch):
    result = [{"name": "PROJ-OTHER-1", "company": OTHER_COMPANY}]
    frappe, module = _load_site_endpoint(monkeypatch, result)

    with pytest.raises(frappe.PermissionError, match="outside the agency Company"):
        _site_read(module)

    assert len(frappe.list_calls) == 1


def test_site_endpoint_refuses_when_frappe_field_level_permissions_hide_a_requested_field(monkeypatch):
    result = [{"name": "PROJ-0001", "company": AGENCY}]
    frappe, module = _load_site_endpoint(monkeypatch, result)

    with pytest.raises(frappe.ValidationError, match="missing requested fields: project_name"):
        module.complete_read(
            doctype=PROJECT,
            filters=[["company", "=", AGENCY]],
            fields=["name", "company", "project_name"],
            company=AGENCY,
        )

    assert len(frappe.list_calls) == 1


def test_site_endpoint_keeps_the_site_company_filter_and_rejects_a_mismatched_binding(monkeypatch):
    frappe, module = _load_site_endpoint(monkeypatch, [])

    with pytest.raises(frappe.PermissionError, match="does not match"):
        module.complete_read(
            doctype=PROJECT,
            filters=[["company", "=", OTHER_COMPANY]],
            fields=["name", "company"],
            company=OTHER_COMPANY,
        )

    assert frappe.list_calls == []


def test_site_endpoint_rejects_unsupported_fields_and_filter_operators_before_list_query(monkeypatch):
    frappe, module = _load_site_endpoint(monkeypatch, [])

    with pytest.raises(frappe.ValidationError, match="does not exist"):
        module.complete_read(
            doctype=PROJECT,
            filters=[["company", "=", AGENCY]],
            fields=["name", "company", "not_a_field"],
            company=AGENCY,
        )
    with pytest.raises(frappe.ValidationError, match="unsupported operator"):
        module.complete_read(
            doctype=PROJECT,
            filters=[["company", "!=", AGENCY]],
            fields=["name", "company"],
            company=AGENCY,
        )

    assert frappe.list_calls == []


@pytest.mark.parametrize(
    "database, message",
    [
        (_SiteDatabase(db_type="postgres"), "require MariaDB"),
        (_SiteDatabase(isolation="READ-COMMITTED"), "require session isolation REPEATABLE READ"),
        (_SiteDatabase(autocommit=1), "require autocommit to be disabled"),
        (_SiteDatabase(in_transaction=0), "no active MariaDB transaction"),
        (_SiteDatabase(engine="MyISAM"), "transactional storage prerequisites"),
    ],
)
def test_site_endpoint_preserves_database_preconditions_and_refuses_unverified_sessions(
    monkeypatch, database, message
):
    frappe, module = _load_site_endpoint(monkeypatch, [], database=database)

    with pytest.raises(frappe.ValidationError, match=message):
        _site_read(module)

    assert frappe.list_calls == []


def test_site_endpoint_refuses_malformed_list_results(monkeypatch):
    for result in (None, {}, "not rows", [None], [{"company": AGENCY}]):
        frappe, module = _load_site_endpoint(monkeypatch, result)
        with pytest.raises(frappe.ValidationError):
            _site_read(module)
        assert len(frappe.list_calls) == 1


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
    assert set(payload) == {"doctype", "filters", "fields", "company"}
    assert not any(path.endswith("/count") or path.startswith("/api/resource/") for path in fake.paths())


def test_the_site_result_is_returned_in_the_deterministic_order_requested():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = rows("PROJ-0003", "PROJ-0001", "PROJ-0002")

    result = _client(fake).list_complete(PROJECT, [])

    assert [row["name"] for row in result] == ["PROJ-0001", "PROJ-0002", "PROJ-0003"]


def test_a_missing_single_query_attestation_is_refused():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = rows("PROJ-0001")
    fake.overrides[AGENCY_COMPLETE_READ_PATH] = lambda _request: httpx.Response(
        200,
        json={
            "message": {
                "doctype": PROJECT,
                "company": AGENCY,
                "rows": rows("PROJ-0001"),
                "read_consistency": "unverified",
            }
        },
    )

    with pytest.raises(Exception, match="one permission-aware list evaluation"):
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
                "read_consistency": "single-permission-aware-query",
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
                "read_consistency": "single-permission-aware-query",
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
    assert set(reader.calls[0]) == {"doctype", "filters", "fields", "operation"}


def test_an_ordinary_page_remains_a_separate_non_complete_read():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = rows(*(f"PROJ-{index:04d}" for index in range(5)))

    page = _client(fake).list_page(PROJECT, [], fields=["name"], limit=2)

    assert [row["name"] for row in page] == ["PROJ-0000", "PROJ-0001"]
    assert [method for method, _path, _params, _payload in fake.requests] == ["GET"]
