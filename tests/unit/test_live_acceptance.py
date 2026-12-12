from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import finance_platform.staging.acceptance as acceptance_module
from finance_platform.staging.acceptance import (
    AcceptanceError, CORE_READ_ONLY, MUTATION, MUTATING_TESTS, build_mutating_user_targets,
    build_read_only_test_plan, parse_pytest_result, run_suite, sanitize,
    validate_environment, validate_mutating_evidence,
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


def test_pytest_result_parser_distinguishes_pass_skip_and_failure() -> None:
    passed = parse_pytest_result("read_check", 0, ". 1 passed in 0.01s")
    skipped = parse_pytest_result(
        "missing_rows", 0,
        "s\nSKIPPED [1] tests/integration/test_frappe_site_contract.py:99: no non-Company rows",
    )
    failed = parse_pytest_result(
        "bad_runtime", 1,
        "FAILED tests/integration/test_frappe_site_contract.py::bad_runtime - AssertionError: "
        "the confirmed Site state did not match the expected state",
    )
    assert [(passed.status, skipped.status, failed.status)] == [("PASS", "SKIP", "FAIL")]
    assert skipped.reason == "no non-Company rows"
    assert failed.reason == "AssertionError: the confirmed Site state did not match the expected state"





def _valid_mutating_evidence() -> dict:
    return {
        "apply_restore": {
            "state_transition": True,
            "stale_cas_conflict_http_status": 409,
        },
        "non_company_preservation": {
            "state_transition": True,
            "restoration_verified": True,
            "preserved": True,
        },
        "concurrent_restore": {
            "winner": "target_a",
            "loser": "target_b",
            "loser_http_status": 409,
            "winner_readback_verified": True,
        },
        "client_rollback": {
            "confirmed_journal_restored": True,
            "stale_journal_refused": True,
            "unconfirmed_journals_refused": True,
            "independent_readback_verified": True,
        },
        "cleanup": [
            {
                "test": name,
                "outcome": "restored-and-independently-verified",
                "non_company_baseline_verified": True,
            }
            for name in MUTATING_TESTS
        ],
    }


def test_mutating_suite_stops_immediately_after_first_failure(monkeypatch, capsys) -> None:
    launched = []

    def fake_run(command, **kwargs):
        launched.append(command[-1].rsplit("::", 1)[-1])
        return SimpleNamespace(returncode=1, stdout="FAILED\n", stderr="")

    monkeypatch.setattr(acceptance_module.subprocess, "run", fake_run)
    assert not run_suite("Mutating acceptance", ("first", "second", "third"), ENV, fail_fast=True)
    assert launched == ["first"]
    assert "[FAIL] first: pytest exited with status 1" in capsys.readouterr().out


def test_mutating_suite_stops_immediately_after_first_skip(monkeypatch, capsys) -> None:
    launched = []

    def fake_run(command, **kwargs):
        launched.append(command[-1].rsplit("::", 1)[-1])
        return SimpleNamespace(
            returncode=0,
            stdout="SKIPPED [1] tests/example.py:17: cleanup prerequisite was refused",
            stderr="",
        )

    monkeypatch.setattr(acceptance_module.subprocess, "run", fake_run)
    assert not run_suite("Mutating acceptance", ("first", "second"), ENV, fail_fast=True)
    assert launched == ["first"]
    assert "[SKIP] first: cleanup prerequisite was refused" in capsys.readouterr().out


def test_fully_passing_mutating_suite_executes_all_four_tests(monkeypatch) -> None:
    launched = []

    def fake_run(command, **kwargs):
        launched.append(command[-1].rsplit("::", 1)[-1])
        return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

    monkeypatch.setattr(acceptance_module.subprocess, "run", fake_run)
    assert run_suite("Mutating acceptance", MUTATING_TESTS, ENV, fail_fast=True)
    assert launched == list(MUTATING_TESTS)


def test_read_only_suite_keeps_collecting_after_a_failure(monkeypatch) -> None:
    launched = []
    results = [
        SimpleNamespace(returncode=1, stdout="FAILED", stderr=""),
        SimpleNamespace(returncode=0, stdout="1 passed", stderr=""),
    ]

    def fake_run(command, **kwargs):
        launched.append(command[-1].rsplit("::", 1)[-1])
        return results[len(launched) - 1]

    monkeypatch.setattr(acceptance_module.subprocess, "run", fake_run)
    assert not run_suite("Read-only acceptance", ("first", "second"), ENV)
    assert launched == ["first", "second"]


def test_mutating_evidence_accepts_only_complete_verified_records() -> None:
    assert validate_mutating_evidence(_valid_mutating_evidence()) == []


def test_mutating_evidence_rejects_false_missing_contradictory_and_unexpected_values() -> None:
    invalid = []

    evidence = _valid_mutating_evidence()
    evidence["apply_restore"]["state_transition"] = False
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["apply_restore"]["stale_cas_conflict_http_status"] = 500
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["non_company_preservation"]["restoration_verified"] = False
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["non_company_preservation"]["preserved"] = 0
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["concurrent_restore"]["loser"] = "target_a"
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["concurrent_restore"]["winner"] = []
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["concurrent_restore"]["loser_http_status"] = True
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["concurrent_restore"]["winner_readback_verified"] = False
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["client_rollback"]["stale_journal_refused"] = False
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["client_rollback"]["unexpected"] = True
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["cleanup"][1]["test"] = evidence["cleanup"][0]["test"]
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["cleanup"][0]["outcome"] = "restored"
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["cleanup"][0]["outcome"] = []
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["cleanup"][0]["non_company_baseline_verified"] = False
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["cleanup"].pop()
    invalid.append(evidence)

    evidence = _valid_mutating_evidence()
    evidence["apply_restore"]["unexpected"] = True
    invalid.append(evidence)

    assert all(validate_mutating_evidence(candidate) for candidate in invalid)


def test_cleanup_evidence_is_tagged_once_for_each_mutating_test() -> None:
    source = (ROOT / "tests/integration/test_frappe_site_contract.py").read_text()
    names = re.findall(r'test_name="(test_[A-Za-z0-9_]+)"', source)
    assert len(names) == 4
    assert set(names) == set(MUTATING_TESTS)
    assert '"test": test_name' in source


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
