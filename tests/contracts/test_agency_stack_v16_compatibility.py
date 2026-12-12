"""Frappe 16 source-lock and adapter contract tests for the Agency Site."""

from __future__ import annotations

import json
import re
from pathlib import Path

from finance_platform.domain.gl import CANCELLATION_SOURCE, GL_ENTRY_FIELDS, PRECISION_SOURCE, SOURCE
from finance_platform.integrations.frappe.client import API_VERSIONS, ResourceRoute, resource_route
from finance_platform.integrations.frappe_crm.client import (
    CRM_REQUIRED_DOCTYPES, DEAL_IDENTITY_FIELD, FrappeCrmClient,
)
from finance_platform.integrations.erpnext.client import ErpRoute, erp_route

ROOT = Path(__file__).resolve().parents[2]
LOCK_PATH = ROOT / "deploy" / "agency-site" / "apps.lock.json"


def load_lock() -> dict[str, object]:
    value = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def version_tuple(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?", value)
    assert match is not None, f"invalid semantic version: {value!r}"
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def assert_satisfies(version: str, requirement: str) -> None:
    actual = version_tuple(version)
    for clause in requirement.split(","):
        clause = clause.strip()
        if clause.startswith(">="):
            assert actual >= version_tuple(clause[2:])
        elif clause.startswith("<"):
            assert actual < version_tuple(clause[1:])
        else:
            raise AssertionError(f"unsupported dependency clause: {clause!r}")


def test_agency_pins_are_exact_and_dependency_ranges_intersect() -> None:
    lock = load_lock()
    bench, apps = lock["bench"], lock["apps"]
    assert isinstance(bench, dict) and isinstance(apps, list)
    frappe = bench["frappe"]
    assert isinstance(frappe, dict)
    assert (frappe["version"], frappe["ref"], frappe["sha"]) == (
        "16.65.0", "version-16", "314dec450f578db4f4cd1987b152563648b32010"
    )
    assert bench["python"] == "3.14"
    assert bench["python_requirement"] == ">=3.14,<3.15"
    by_name = {app["name"]: app for app in apps if isinstance(app, dict)}
    erpnext, crm = by_name["erpnext"], by_name["crm"]
    assert (erpnext["version"], erpnext["ref"], erpnext["sha"]) == (
        "16.63.0", "version-16", "316a03a7b660b672b40f23c75c920128a924669e"
    )
    assert (crm["version"], crm["ref"], crm["sha"]) == (
        "16.8.0", "v16.8.0", "b625726a5a02a1610c8e4d79ddc907a5a7220638"
    )
    for app in (frappe, erpnext, crm):
        assert re.fullmatch(r"[0-9a-f]{40}", app["sha"])
    assert_satisfies(frappe["version"], erpnext["frappe_dependency"])
    assert_satisfies(frappe["version"], crm["frappe_dependency"])


def test_the_whole_repository_declares_one_python_line() -> None:
    """One 3.14 line for the repository, not a separate range per runtime.

    Asserted textually rather than by parsing TOML: this module is imported by every suite run, and a
    text assertion cannot drift with a parser's version.
    """
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'requires-python = ">=3.14,<3.15"' in project
    assert 'pythonVersion = "3.14"' in project
    assert (ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.14"

    # These are separate deployable customer extensions and remain independent of the
    # agency platform's interpreter floor.
    for extension in (
        ROOT / "site_extension" / "pyproject.toml",
        ROOT / "deploy" / "site-extension" / "pyproject.toml",
    ):
        text = extension.read_text(encoding="utf-8")
        assert 'requires-python = ">=3.10"' in text


def test_customer_site_versions_remain_independent_from_agency_pins() -> None:
    policy = load_lock()["customer_sites"]
    assert policy["version_policy"] == "independent"
    assert policy["enforced_agency_pins"] is False
    assert policy["site_extension_supported_frappe"] == ">=15.0.0,<17.0.0"
    assert policy["site_extension_supported_erpnext"] == ">=15.0.0,<17.0.0"
    extension = (ROOT / "site_extension" / "pyproject.toml").read_text(encoding="utf-8")
    assert 'frappe = ">=15.0.0,<17.0.0"' in extension
    assert 'erpnext = ">=15.0.0,<17.0.0"' in extension


def test_frappe_v16_resource_and_erpnext_v2_routes_match_adapter_contract() -> None:
    assert API_VERSIONS == ("v1", "v2")
    assert resource_route("GET", "/api/resource/CRM Lead") == ResourceRoute("list", "CRM Lead")
    assert resource_route("POST", "/api/resource/CRM Lead") == ResourceRoute("create", "CRM Lead")
    assert resource_route("GET", "/api/resource/CRM Deal/DEAL-0001") == ResourceRoute(
        "get", "CRM Deal", "DEAL-0001"
    )
    assert erp_route("GET", "/api/v2/doctype/GL Entry/count", api_version="v2") == ErpRoute(
        "count", "GL Entry"
    )
    assert erp_route(
        "POST", "/api/v2/document/Purchase Invoice/PI-0001/method/submit", api_version="v2"
    ) == ErpRoute("submit", "Purchase Invoice", "PI-0001")


def test_crm_168_required_doctypes_identity_and_capabilities_match_lock() -> None:
    contract = load_lock()["adapter_contracts"]
    assert tuple(contract["crm_required_doctypes"]) == CRM_REQUIRED_DOCTYPES
    assert DEAL_IDENTITY_FIELD == "platform_opportunity_id"
    assert FrappeCrmClient.SUBMIT_OPERATION is None


def test_erpnext_1663_gl_entry_schema_covers_all_adapter_fields() -> None:
    upstream_fields = set(load_lock()["adapter_contracts"]["erpnext_gl_entry_fields"])
    assert (set(GL_ENTRY_FIELDS) - {"name"}) <= upstream_fields


def test_gl_and_precision_provenance_uses_frappe_16_and_erpnext_16() -> None:
    assert SOURCE.startswith(
        "erpnext@316a03a7b660b672b40f23c75c920128a924669e:"
    )
    assert SOURCE.endswith("erpnext/accounts/doctype/purchase_invoice/purchase_invoice.py")
    assert CANCELLATION_SOURCE.startswith(
        "erpnext@316a03a7b660b672b40f23c75c920128a924669e:"
    )
    assert PRECISION_SOURCE.startswith(
        "frappe@314dec450f578db4f4cd1987b152563648b32010:"
    )
