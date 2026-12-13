"""The Agency extension's read-only connection facts against a scripted Frappe.

The extension app's own rules, without a Bench: a fake ``frappe`` module stands in for the
framework so the endpoint's integration-allowlist boundary and its permission answers can be
asserted directly. What this proves is the endpoint's contract: only a Site-configured integration
account receives its own identity and its own ``frappe.has_permission`` answers for exactly the
DocTypes and permission types the platform's Agency connection verification checks. What it cannot
prove is anything about a real Frappe's permission engine, which the live acceptance on the real
Agency Site remains responsible for.
"""

from __future__ import annotations

import importlib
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

#: The permission answers the fake framework reports for the integration user: everything the
#: platform requires. A test that flips one of these proves the answer is the framework's own,
#: not a hard-coded shape.
FULL_PERMISSIONS = {
    ("Customer", "read"): True,
    ("Customer", "write"): True,
    ("CRM Deal", "read"): True,
}


class Refused(Exception):
    """frappe.PermissionError stand-in."""


class DoesNotExist(Exception):
    """frappe.DoesNotExistError stand-in."""


class Validation(Exception):
    """frappe.ValidationError stand-in."""


class FakeFrappeSite:
    """One scripted Frappe session: who calls, what the allowlist holds, what is permitted."""

    def __init__(
        self,
        *,
        permissions: dict[tuple[str, str], bool] | None = None,
    ) -> None:
        self.session_user = INTEGRATION_USER
        self.allowlisted = [INTEGRATION_USER, OTHER_INTEGRATION_USER]
        self.permissions = dict(
            FULL_PERMISSIONS if permissions is None else permissions
        )
        self.permission_answers: list[tuple[str, str, object]] = []
        self.written_documents: list[tuple[str, dict]] = []

    def has_permission(self, doctype, ptype, doc=None, user=None, **kw):
        self.permission_answers.append((doctype, ptype, user))
        return bool(self.permissions.get((doctype, ptype), False))


def install_fake_frappe(monkeypatch, site: FakeFrappeSite):
    fake_frappe = types.ModuleType("frappe")
    fake_frappe.__path__ = []
    fake_frappe.PermissionError = Refused
    fake_frappe.DoesNotExistError = DoesNotExist
    fake_frappe.ValidationError = Validation
    fake_frappe.parse_json = lambda value: value
    fake_frappe.session = SimpleNamespace(user=site.session_user)
    fake_frappe.conf = SimpleNamespace(
        get=lambda key: {
            "finance_platform_staging_integration_users": site.allowlisted,
        }.get(key)
    )
    fake_frappe.db = types.SimpleNamespace(exists=lambda doctype, name: False)
    fake_frappe.whitelist = lambda **kwargs: (lambda function: function)
    fake_frappe.throw = lambda message, exception=None: (_ for _ in ()).throw(
        (exception or Refused)(message)
    )
    fake_frappe.has_permission = site.has_permission
    fake_permissions = types.ModuleType("frappe.permissions")
    monkeypatch.setitem(sys.modules, "frappe", fake_frappe)
    monkeypatch.setitem(sys.modules, "frappe.permissions", fake_permissions)
    monkeypatch.syspath_prepend(str(EXTENSION))
    for module in (
        "finance_platform_staging",
        "finance_platform_staging.api",
        "finance_platform_staging.company_update",
        "finance_platform_staging.customer_origin",
        "finance_platform_staging.connection_facts",
    ):
        sys.modules.pop(module, None)
    return importlib.import_module("finance_platform_staging.connection_facts")


@pytest.fixture()
def facts(monkeypatch):
    site = FakeFrappeSite()
    module = install_fake_frappe(monkeypatch, site)
    return site, module


def test_an_allowlisted_integration_user_receives_its_own_facts(facts):
    site, module = facts
    answer = module.connection_facts()
    assert answer == {
        "user": INTEGRATION_USER,
        "permissions": {
            "Customer": {"read": True, "write": True},
            "CRM Deal": {"read": True},
        },
    }
    # The answers came from the framework's own permission call, once per permission type.
    assert site.permission_answers == [
        ("Customer", "read", None),
        ("Customer", "write", None),
        ("CRM Deal", "read", None),
    ]


def test_a_caller_outside_the_integration_allowlist_is_refused(facts):
    site, module = facts
    site.session_user = PLAIN_USER
    module.frappe.session.user = PLAIN_USER
    with pytest.raises(Refused, match="not a Site-authorized integration account"):
        module.connection_facts()
    assert site.permission_answers == []


def test_the_guest_caller_is_refused_before_any_permission_work(facts):
    site, module = facts
    site.session_user = "Guest"
    module.frappe.session.user = "Guest"
    with pytest.raises(Refused, match="authenticated"):
        module.connection_facts()
    assert site.permission_answers == []


def test_the_permission_answers_are_the_frameworks_own_not_a_fixed_shape(facts):
    site, module = facts
    site.permissions[("Customer", "write")] = False
    site.permissions[("CRM Deal", "read")] = False
    answer = module.connection_facts()
    assert answer["permissions"]["Customer"]["write"] is False
    assert answer["permissions"]["CRM Deal"]["read"] is False
    # A false answer is reported, not corrected: the endpoint never widens what it reports.


def test_the_endpoint_answers_only_the_caller_and_no_other_identity(facts):
    site, module = facts
    site.session_user = OTHER_INTEGRATION_USER
    module.frappe.session.user = OTHER_INTEGRATION_USER
    answer = module.connection_facts()
    assert answer["user"] == OTHER_INTEGRATION_USER


def test_the_endpoint_takes_no_arguments_and_mutates_nothing(facts):
    site, module = facts
    before = dict(site.permissions)
    module.connection_facts()
    assert site.permissions == before
    assert site.written_documents == []
    assert module.PERMISSION_FACTS == (
        ("Customer", ("read", "write")),
        ("CRM Deal", ("read",)),
    )


def test_the_extension_answers_exactly_what_the_platform_requires_and_provisioning_establishes(facts):
    """The three permission lists must never drift.

    The Site-side facts the extension answers, the platform's connection verification
    requirement, and the provisioning stage's grants describe one contract from three sides:
    the extension answers exactly what the platform's verification requires, and provisioning
    establishes that set plus the read-only facts the verification itself reads (the Company,
    the native CRM gate and the ERPNext CRM Settings).
    """
    import re

    from finance_platform.integrations.erpnext import agency_connection

    _site, module = facts
    extension = {
        (doctype, ptype)
        for doctype, ptypes in module.PERMISSION_FACTS
        for ptype in ptypes
    }
    platform = set(agency_connection.REQUIRED_PERMISSIONS)
    assert platform == extension

    script = (REPO / "deploy" / "agency-site" / "provision.sh").read_text(encoding="utf-8")
    block = script.split("REQUIRED_PERMISSIONS = (", 1)[1].split(")\n", 1)[0]
    provisioned = {tuple(match) for match in re.findall(r'\("([^"]+)", "([^"]+)"\)', block)}
    assert platform <= provisioned
    # And the read-only facts the verification reads beyond the origin-claim permissions.
    assert {("Company", "read"), ("ERPNext CRM Settings", "read"), ("CRM Settings", "read")} <= provisioned
