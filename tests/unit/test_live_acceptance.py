from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from finance_platform.staging.acceptance import (
    AcceptanceError, CORE_READ_ONLY, MUTATION, MUTATING_TESTS, build_mutating_user_targets,
    OutcomeCollector, build_read_only_test_plan, sanitize, validate_environment,
)

ROOT = Path(__file__).resolve().parents[2]
ENV = {
    "FINPLAT_FRAPPE_SITE_URL": "https://staging.example.test",
    "FINPLAT_FRAPPE_API_KEY": "test-key",
    "FINPLAT_FRAPPE_API_SECRET": "test-secret",
    "FINPLAT_STAGING_USERS": json.dumps([
        {"user": "integration-a@example.test", "roles": ["Accounts User"], "companies": ["Example Co"]},
        {"user": "integration-b@example.test", "roles": ["Sales User"], "companies": ["Example Co"]},
    ]),
}


def test_required_secrets_and_exact_user_schema_are_validated() -> None:
    with pytest.raises(AcceptanceError, match="Missing required environment variables"):
        validate_environment("read-only", {})
    with pytest.raises(AcceptanceError, match="exactly user, roles and companies"):
        validate_environment("read-only", dict(ENV, FINPLAT_STAGING_USERS='[{"user":"x"}]'))


def test_site_url_and_extension_pin_are_validated() -> None:
    with pytest.raises(AcceptanceError, match="must use HTTPS"):
        validate_environment("read-only", dict(ENV, FINPLAT_FRAPPE_SITE_URL="http://staging.example.test"))
    with pytest.raises(AcceptanceError, match="requires FINPLAT_STAGING_EXTENSION_VERSION=0.3.0"):
        validate_environment("read-only", dict(ENV, FINPLAT_STAGING_EXTENSION_VERSION="0.4.0"))


def test_read_only_refuses_mutation_authorization_and_mutating_requires_both() -> None:
    with pytest.raises(AcceptanceError, match="Read-only acceptance refuses"):
        validate_environment("read-only", dict(ENV, **{MUTATION[0]: "1"}))
    with pytest.raises(AcceptanceError, match="both FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1"):
        validate_environment("mutating", ENV)
    confirmed = dict(ENV, **{MUTATION[0]: "1", MUTATION[1]: "1"})
    assert len(validate_environment("mutating", confirmed)) == 2


def test_temporary_targets_use_existing_roles_and_force_a_transition() -> None:
    users = json.loads(ENV["FINPLAT_STAGING_USERS"])
    targets = build_mutating_user_targets(users)
    assert targets[0]["roles"] != users[0]["roles"]
    assert targets[1]["roles"] != users[1]["roles"]
    assert targets[0]["roles"] != targets[1]["roles"]
    assert {r for u in targets for r in u["roles"]} <= {r for u in users for r in u["roles"]}
    assert [u["user"] for u in targets] == [u["user"] for u in users]
    assert [u["companies"] for u in targets] == [u["companies"] for u in users]


def test_target_builder_fails_without_two_users_or_two_roles() -> None:
    with pytest.raises(AcceptanceError, match="at least two dedicated integration users"):
        build_mutating_user_targets([{"user": "a", "roles": ["Accounts User"], "companies": ["Co"]}])
    users = [
        {"user": "a", "roles": ["Accounts User"], "companies": ["Co"]},
        {"user": "b", "roles": ["Accounts User"], "companies": ["Co"]},
    ]
    with pytest.raises(AcceptanceError, match="two distinct roles"):
        build_mutating_user_targets(users)


def test_read_only_plan_excludes_write_based_negative_probes() -> None:
    selected, not_run = build_read_only_test_plan(ENV)
    assert selected[:len(CORE_READ_ONLY)] == list(CORE_READ_ONLY)
    assert not any(x.startswith("test_company_") or "precision" in x or "voucher" in x for x in selected)
    assert len(not_run) == 5
    assert all("apply_permissions" in reason or "restore_state" in reason
               for _, reason in not_run if reason.startswith("excluded"))


def test_configured_optional_read_only_evidence_is_selected() -> None:
    configured = dict(ENV, FINPLAT_FRAPPE_COMPANY="Co", FINPLAT_FRAPPE_CURRENCY="USD",
                      FINPLAT_FRAPPE_VOUCHER="SINV-1")
    selected, _ = build_read_only_test_plan(configured)
    assert "test_company_uses_the_typed_count_and_read_contract" in selected
    assert "test_both_gl_amount_fields_match_the_documented_precision_contract" in selected
    assert "test_submitted_voucher_and_nonempty_gl_set_are_complete_and_company_attributed" in selected


def test_pytest_result_collector_keeps_exact_skip_and_failure_reasons() -> None:
    from types import SimpleNamespace

    collector = OutcomeCollector()
    collector.pytest_runtest_logreport(SimpleNamespace(
        nodeid="tests/integration/test_frappe_site_contract.py::read_check",
        when="call", passed=True, skipped=False, failed=False, longrepr=None,
    ))
    collector.pytest_runtest_logreport(SimpleNamespace(
        nodeid="tests/integration/test_frappe_site_contract.py::missing_rows",
        when="setup", passed=False, skipped=True, failed=False,
        longrepr=("tests/integration/test_frappe_site_contract.py", 99, "Skipped: no non-Company rows"),
    ))
    collector.pytest_runtest_logreport(SimpleNamespace(
        nodeid="tests/integration/test_frappe_site_contract.py::bad_runtime",
        when="call", passed=False, skipped=False, failed=True, longrepr="wrong session isolation",
    ))
    assert [(item.name, item.status) for item in collector.outcomes.values()] == [
        ("read_check", "PASS"), ("missing_rows", "SKIP"), ("bad_runtime", "FAIL")
    ]
    assert collector.outcomes["missing_rows"].reason.startswith("Skipped: no non-Company rows")


def test_failure_details_are_redacted() -> None:
    safe = sanitize("integration-a@example.test at staging.example.test test-secret", ENV)
    assert "integration-a@example.test" not in safe
    assert "staging.example.test" not in safe
    assert "test-secret" not in safe


def test_workflow_is_dispatch_only_and_separates_readonly_and_mutating() -> None:
    text = (ROOT / ".github/workflows/staging-live-acceptance.yml").read_text()
    body = re.search(r"(?m)^on:\n((?:[ \t].*\n)+)", text)
    assert body and re.search(r"(?m)^\s+workflow_dispatch:", body.group(1))
    assert not re.search(r"(?m)^\s+(pull_request|push):", body.group(1))
    readonly = text.split("  read_only:\n", 1)[1].split("  mutating:\n", 1)[0]
    assert "environment: staging-live-acceptance" in readonly
    assert all(name not in readonly for name in MUTATION)
    assert all(name in text.split("  mutating:\n", 1)[1] for name in MUTATION)
    assert "upload-artifact" not in text and "github.sha" in text
    assert len(MUTATING_TESTS) == 4
