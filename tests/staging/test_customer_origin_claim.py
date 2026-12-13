"""The Agency extension's Customer-origin claim against a scripted Frappe.

The extension app's own rules, without a Bench: a fake ``frappe`` module stands in for the
framework so the claim's authorization boundary, its Deal verification and its refusal branches can
be asserted directly. What this cannot show is the property the endpoint exists for - two
independent MariaDB transactions racing on one row - which needs the live acceptance on the real
Agency Site (`tests/integration/test_agency_customer_origin_concurrency.py`).

These tests assert the endpoint's contract as of the 0.5.0 authorization boundary: the caller must
be one of the Site's configured integration accounts, the Deal must exist and be readable by the
caller's own CRM permission, and the Customer write permission is still checked through the
framework against the locked document.
"""

from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
EXTENSION = REPO / "deploy" / "site-extension"

INTEGRATION_USER = "finplat-agency@agency.example.test"
OTHER_INTEGRATION_USER = "finplat-customer@agency.example.test"
PLAIN_USER = "sales@agency.example.test"
CUSTOMER = "CUST-ORIGIN-1"
DEAL = "CRM-DEAL-0001"
OTHER_DEAL = "CRM-DEAL-0002"


class Refused(Exception):
    """frappe.PermissionError stand-in."""


class DoesNotExist(Exception):
    """frappe.DoesNotExistError stand-in."""


class Validation(Exception):
    """frappe.ValidationError stand-in."""


class FakeCustomerDocument:
    """The locked Customer document the endpoint reads and writes."""

    def __init__(self, name: str, crm_deal: str = "") -> None:
        self.doctype = "Customer"
        self.name = name
        self.crm_deal = crm_deal
        self.meta = SimpleNamespace(has_field=lambda field: field == "crm_deal")
        self.flags = SimpleNamespace(ignore_permissions=False)
        self.saved = False

    def get(self, field):
        return getattr(self, field, "")

    def save(self):
        self.saved = True
        return self


class FakeFrappeSite:
    """One scripted Frappe session: who calls, what exists, what is permitted, what is locked."""

    def __init__(self, *, deal_exists: bool = True, deal_readable: bool = True,
                 customer_writable: bool = True) -> None:
        self.session_user = INTEGRATION_USER
        self.allowlisted = [INTEGRATION_USER, OTHER_INTEGRATION_USER]
        self.existing_deals = {DEAL, OTHER_DEAL} if deal_exists else set()
        self.deal_readable = deal_readable
        self.customer_writable = customer_writable
        self.customer = FakeCustomerDocument(CUSTOMER)
        self.sql_rows: dict[str, list[dict]] = {}
        self.sql_queries: list[str] = []

    def document(self, crm_deal: str = "") -> FakeCustomerDocument:
        self.customer = FakeCustomerDocument(CUSTOMER, crm_deal)
        return self.customer

    def db_sql(self, query, params=None, as_dict=False):
        self.sql_queries.append(query)
        normalized = " ".join(str(query).split()).lower()
        if "select engine from information_schema.tables" in normalized:
            return [{"engine": "innodb"}]
        if "@@session.autocommit" in normalized:
            return [{"autocommit": "0"}]
        if "in_transaction" in normalized:
            return [{"Variable_name": "In_transaction", "Value": "1"}]
        if "crm_deal" in normalized and "for update" in normalized:
            return [{"crm_deal": self.customer.crm_deal}]
        raise AssertionError(f"unexpected sql: {query}")


def install_fake_frappe(monkeypatch, site: FakeFrappeSite):
    fake_frappe = types.ModuleType("frappe")
    fake_frappe.__path__ = []
    fake_frappe.PermissionError = Refused
    fake_frappe.DoesNotExistError = DoesNotExist
    fake_frappe.ValidationError = Validation
    fake_frappe.session = SimpleNamespace(user=site.session_user)
    fake_frappe.conf = SimpleNamespace(
        get=lambda key: {
            "finance_platform_staging_integration_users": site.allowlisted,
        }.get(key)
    )
    fake_frappe.db = SimpleNamespace(
        db_type="mariadb",
        exists=lambda doctype, name: name in site.existing_deals,
        sql=site.db_sql,
    )
    fake_frappe.whitelist = lambda **kwargs: (lambda function: function)
    fake_frappe.throw = lambda message, exception=None: (_ for _ in ()).throw(
        (exception or Refused)(message)
    )
    fake_frappe.has_permission = lambda doctype, ptype, doc=None: (
        (ptype == "read" and site.deal_readable) if doctype == "CRM Deal"
        else (ptype == "write" and site.customer_writable)
    )
    fake_frappe.get_doc = lambda doctype, name=None, for_update=False: (
        site.customer if doctype == "Customer" and name == CUSTOMER
        else (_ for _ in ()).throw(AssertionError(f"unexpected get_doc: {doctype}, {name}"))
    )
    monkeypatch.setitem(sys.modules, "frappe", fake_frappe)
    monkeypatch.syspath_prepend(str(EXTENSION))
    for module in (
        "finance_platform_staging",
        "finance_platform_staging.api",
        "finance_platform_staging.company_update",
        "finance_platform_staging.customer_origin",
    ):
        sys.modules.pop(module, None)
    return importlib.import_module("finance_platform_staging.customer_origin")


@pytest.fixture()
def origin(monkeypatch):
    site = FakeFrappeSite()
    module = install_fake_frappe(monkeypatch, site)
    return site, module


def test_an_allowlisted_integration_user_claims_the_empty_origin(origin):
    site, module = origin
    answer = module.claim_origin(customer=CUSTOMER, deal=DEAL)
    assert answer == {"claimed": True, "crm_deal": DEAL, "customer": CUSTOMER}
    assert site.customer.saved and site.customer.crm_deal == DEAL


def test_a_caller_outside_the_integration_allowlist_is_refused_and_writes_nothing(origin):
    site, module = origin
    site.session_user = PLAIN_USER
    module.frappe.session.user = PLAIN_USER
    with pytest.raises(Refused, match="not a Site-authorized integration account"):
        module.claim_origin(customer=CUSTOMER, deal=DEAL)
    assert not site.customer.saved and site.customer.crm_deal == ""


def test_the_guest_caller_is_refused_before_any_database_work(origin):
    site, module = origin
    site.session_user = "Guest"
    module.frappe.session.user = "Guest"
    with pytest.raises(Refused, match="authenticated"):
        module.claim_origin(customer=CUSTOMER, deal=DEAL)
    assert site.sql_queries == []


def test_a_nonexistent_deal_is_refused_and_no_origin_is_written(origin):
    site, module = origin
    with pytest.raises(DoesNotExist, match="does not exist"):
        module.claim_origin(customer=CUSTOMER, deal="CRM-DEAL-DOES-NOT-EXIST")
    assert not site.customer.saved and site.customer.crm_deal == ""


def test_a_deal_the_caller_may_not_read_is_refused(origin):
    site, module = origin
    site.deal_readable = False
    with pytest.raises(Refused, match="may not read CRM Deal"):
        module.claim_origin(customer=CUSTOMER, deal=DEAL)
    assert not site.customer.saved and site.customer.crm_deal == ""


def test_a_caller_without_customer_write_permission_is_refused(origin):
    site, module = origin
    site.customer_writable = False
    with pytest.raises(Refused, match="may not write Customer"):
        module.claim_origin(customer=CUSTOMER, deal=DEAL)
    assert not site.customer.saved


def test_an_established_origin_is_returned_never_replaced(origin):
    site, module = origin
    site.document(crm_deal=DEAL)
    answer = module.claim_origin(customer=CUSTOMER, deal=OTHER_DEAL)
    assert answer == {"claimed": False, "crm_deal": DEAL, "customer": CUSTOMER}
    assert not site.customer.saved and site.customer.crm_deal == DEAL


def test_malformed_arguments_are_refused_before_any_work(origin):
    site, module = origin
    for customer, deal in ((None, DEAL), ("  ", DEAL), (CUSTOMER, None), (CUSTOMER, "  ")):
        with pytest.raises(Refused, match="must name"):
            module.claim_origin(customer=customer, deal=deal)
    assert site.sql_queries == []


def test_the_site_that_loses_the_written_deal_is_refused(origin):
    site, module = origin
    original_sql = site.db_sql

    def sql_that_reports_something_else(query, params=None, as_dict=False):
        rows = original_sql(query, params, as_dict)
        if "crm_deal" in " ".join(str(query).split()).lower() and "for update" in query:
            return [{"crm_deal": OTHER_DEAL}]
        return rows

    site.db_sql = sql_that_reports_something_else
    module.frappe.db.sql = site.db_sql
    with pytest.raises(Refused, match="did not keep the originating Deal"):
        module.claim_origin(customer=CUSTOMER, deal=DEAL)
