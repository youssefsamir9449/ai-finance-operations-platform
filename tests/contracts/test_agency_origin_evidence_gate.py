"""The Agency origin evidence gate, tested as a program against synthetic evidence.

The gate is what decides that a self-hosted run actually proved the origin race. These tests run
the real gate script against synthetic evidence files and the repository's real locks: a complete,
honest evidence file passes, and every way a run could look like acceptance without being one -
missing or malformed evidence, a wrong run or commit, an observed runtime that drifts from the
lock, one winner not proven, identical connection ids, a loser disagreeing with the persisted
winner, two Customers on one origin, a missing or duplicated scenario, no cleanup, a failed or
skipped test - is refused with a message naming the problem.

The synthetic values are observations an honest run would make: they must satisfy the repository's
actual lock files, which the tests read the same way the gate does.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AGENCY = ROOT / "deploy" / "agency-site"
GATE = AGENCY / "agency_origin_evidence_gate.py"
LOCKS = {
    "frappe": json.loads((AGENCY / "apps.lock.json").read_text(encoding="utf-8"))["bench"]["frappe"]["version"],
    "extension": next(
        app["version"]
        for app in json.loads((AGENCY / "apps.lock.json").read_text(encoding="utf-8"))["apps"]
        if app["name"] == "finance_platform_staging"
    ),
    "mariadb": json.loads((AGENCY / "environment.lock.json").read_text(encoding="utf-8"))["services"]["database"]["version"],
}

RUN_ID = "998877"
SHA = "a" * 40
CUSTOMER = "CUST-RACE-0001"
WINNER_DEAL = "CRM-DEAL-WIN"
LOSER_DEAL = "CRM-DEAL-LOSE"


def _locks() -> dict[str, str]:
    apps = json.loads((AGENCY / "apps.lock.json").read_text(encoding="utf-8"))
    by_name = {app["name"]: app for app in apps["apps"]}
    environment = json.loads((AGENCY / "environment.lock.json").read_text(encoding="utf-8"))
    return {
        "frappe": str(apps["bench"]["frappe"]["version"]),
        "erpnext": str(by_name["erpnext"]["version"]),
        "crm": str(by_name["crm"]["version"]),
        "extension": str(by_name["finance_platform_staging"]["version"]),
        "mariadb": str(environment["services"]["database"]["version"]),
    }


def _environment() -> dict:
    locks = _locks()
    return {
        "workflow_run_id": RUN_ID,
        "commit_sha": SHA,
        "frappe_version": locks["frappe"],
        "erpnext_version": locks["erpnext"],
        "crm_version": locks["crm"],
        "extension_version": locks["extension"],
        "database_engine": "mariadb",
        "database_version": f"{locks['mariadb']}-MariaDB",
        "tabcustomer_engine": "innodb",
        "transaction_isolation": "REPEATABLE-READ",
    }


def _worker(connection_id: str) -> dict:
    return {
        "database_engine": "mariadb",
        "transaction_isolation": "REPEATABLE-READ",
        "frappe_version": _locks()["frappe"],
        "connection_id": connection_id,
        "workflow_run_id": RUN_ID,
        "commit_sha": SHA,
    }


def _scenario(name: str, **extra) -> dict:
    record = {"scenario": name, "workflow_run_id": RUN_ID, "commit_sha": SHA, "workers": []}
    record.update(extra)
    return record


def _scenarios() -> list[dict]:
    return [
        _scenario(
            "two_concurrent_claims_one_winner",
            workers=[_worker("101"), _worker("102")],
            answers=[
                {"claimed": True, "crm_deal": WINNER_DEAL, "customer": CUSTOMER},
                {"claimed": False, "crm_deal": WINNER_DEAL, "customer": CUSTOMER},
            ],
            customer=CUSTOMER,
            winner_deal=WINNER_DEAL,
            loser_deal=LOSER_DEAL,
            persisted_origin=WINNER_DEAL,
            customer_count_with_origin=1,
        ),
        _scenario(
            "repeat_claims_are_idempotent_and_never_overwrite",
            customer=CUSTOMER,
            persisted_origin=WINNER_DEAL,
            attempts=[WINNER_DEAL, WINNER_DEAL, LOSER_DEAL],
        ),
        _scenario("missing_customer_refused", missing="CUST-404"),
        _scenario("malformed_deal_refused", refused_values=["", "   ", None], persisted_origin=""),
        _scenario("nonexistent_deal_refused", refused_deal="CRM-DEAL-NOT-EXIST", persisted_origin=""),
        _scenario("unauthorized_caller_refused", unauthorized_user="readonly@example.test"),
        _scenario(
            "interrupted_request_rolls_back_no_persisted_claim",
            customer=CUSTOMER,
            persisted_origin_after_interruption="",
            retry_origin=WINNER_DEAL,
        ),
        _scenario(
            "non_transactional_storage_refused",
            tabcustomer_engine="innodb",
            missing_doctype="FP Origin Race Missing Doctype",
        ),
        _scenario(
            "http_endpoint_claims_repeats_and_no_overwrite",
            customer=CUSTOMER,
            first_claim=WINNER_DEAL,
            persisted_origin=WINNER_DEAL,
            attempts=[WINNER_DEAL, WINNER_DEAL, LOSER_DEAL],
            http_status_first_claim=200,
            http_status_unauthenticated=403,
            http_status_get=403,
            http_status_nonexistent_deal=404,
        ),
        _scenario(
            "http_two_concurrent_claims_one_winner",
            customer=CUSTOMER,
            winner_deal=WINNER_DEAL,
            loser_deal=LOSER_DEAL,
            persisted_origin=WINNER_DEAL,
            customer_count_with_origin=1,
            responses=[
                {"claimed": True, "crm_deal": WINNER_DEAL, "customer": CUSTOMER},
                {"claimed": False, "crm_deal": WINNER_DEAL, "customer": CUSTOMER},
            ],
        ),
    ]


def _cleanup() -> list[dict]:
    return [
        {
            "scenario": "two_concurrent_claims_one_winner",
            "created": {"customer": CUSTOMER, "deals": [WINNER_DEAL, LOSER_DEAL], "organization": "ORG-1"},
            "deleted": True,
        }
    ]


def _valid_evidence() -> dict:
    return {
        "environment": _environment(),
        "scenarios": _scenarios(),
        "cleanup": _cleanup(),
    }


def _report(tmp_path: Path) -> Path:
    report = tmp_path / "agency-origin.xml"
    report.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuite name="live" tests="9" failures="0" errors="0" skipped="0" time="1.0"/>',
        encoding="utf-8",
    )
    return report


def run_gate(tmp_path: Path, evidence: object, *, report: Path | None = None,
             run_id: str = RUN_ID, sha: str = SHA) -> subprocess.CompletedProcess:
    evidence_path = tmp_path / "agency-origin-evidence.json"
    if evidence is None:
        pass  # no evidence file at all: the run that produced nothing
    elif isinstance(evidence, str):
        evidence_path.write_text(evidence, encoding="utf-8")
    else:
        evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
    report_path = report if report is not None else _report(tmp_path)
    environment = {k: v for k, v in os.environ.items() if k not in ("GITHUB_RUN_ID", "GITHUB_SHA")}
    environment |= {"GITHUB_RUN_ID": run_id, "GITHUB_SHA": sha}
    return subprocess.run(
        [
            sys.executable,
            str(GATE),
            "--evidence",
            str(evidence_path),
            "--report",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env=environment,
    )


def test_complete_honest_evidence_passes_the_gate(tmp_path):
    result = run_gate(tmp_path, _valid_evidence())
    assert result.returncode == 0, result.stderr


def test_no_evidence_file_is_a_run_that_did_not_happen(tmp_path):
    evidence_path = tmp_path / "agency-origin-evidence.json"
    result = run_gate(tmp_path, None)
    assert result.returncode == 1
    assert "did not run" in result.stderr
    assert not evidence_path.exists()


def test_malformed_evidence_is_refused(tmp_path):
    result = run_gate(tmp_path, "{not json")
    assert result.returncode == 1
    assert "malformed" in result.stderr


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        (lambda evidence: evidence.pop("environment"), "no observed environment"),
        (lambda evidence: evidence["environment"].update({"frappe_version": "16.66.0"}), "not the locked '16.65.0'"),
        (lambda evidence: evidence["environment"].update({"erpnext_version": "16.64.0"}), "not the locked"),
        (lambda evidence: evidence["environment"].update({"crm_version": "16.9.0"}), "not the locked"),
        (lambda evidence: evidence["environment"].update({"extension_version": "0.4.0"}), "not the locked"),
        (lambda evidence: evidence["environment"].update({"database_engine": "postgres"}), "not MariaDB"),
        (lambda evidence: evidence["environment"].update({"database_version": "10.11.8-MariaDB"}), "does not match the locked"),
        (lambda evidence: evidence["environment"].update({"tabcustomer_engine": "myisam"}), "not InnoDB"),
        (lambda evidence: evidence["environment"].update({"transaction_isolation": "READ COMMITTED"}), "transaction isolation"),
        (lambda evidence: evidence["environment"].update({"commit_sha": "b" * 40}), "does not belong to this run"),
    ],
)
def test_an_observed_runtime_that_drifts_from_the_lock_fails(tmp_path, tamper, message):
    evidence = _valid_evidence()
    tamper(evidence)
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert message in result.stderr


def test_a_scenario_missing_or_duplicated_is_refused(tmp_path):
    evidence = _valid_evidence()
    evidence["scenarios"].pop()
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "scenario records" in result.stderr

    evidence = _valid_evidence()
    evidence["scenarios"][2]["scenario"] = "malformed_deal_refused"
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "exactly once" in result.stderr


def test_evidence_from_another_run_or_commit_is_refused(tmp_path):
    evidence = _valid_evidence()
    for scenario in evidence["scenarios"]:
        scenario["workflow_run_id"] = "123"
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "does not belong to this run" in result.stderr


def test_the_race_must_prove_two_distinct_connections(tmp_path):
    evidence = _valid_evidence()
    race = evidence["scenarios"][0]
    race["workers"][1]["connection_id"] = race["workers"][0]["connection_id"]
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "two independent MariaDB connections" in result.stderr

    evidence = _valid_evidence()
    race = evidence["scenarios"][0]
    for worker in race["workers"]:
        worker.pop("connection_id")
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1


def test_a_worker_on_the_wrong_frappe_or_engine_is_refused(tmp_path):
    evidence = _valid_evidence()
    evidence["scenarios"][0]["workers"][0]["frappe_version"] = "16.64.0"
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "locked Frappe" in result.stderr

    evidence = _valid_evidence()
    evidence["scenarios"][0]["workers"][0]["database_engine"] = "sqlite"
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "MariaDB" in result.stderr


def test_two_winners_or_two_losers_in_the_race_are_refused(tmp_path):
    evidence = _valid_evidence()
    evidence["scenarios"][0]["answers"][1]["claimed"] = True
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "exactly one winning and one losing" in result.stderr


def test_a_loser_reporting_another_origin_is_refused(tmp_path):
    evidence = _valid_evidence()
    evidence["scenarios"][0]["answers"][1]["crm_deal"] = LOSER_DEAL
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "an origin other than the persisted winner" in result.stderr


def test_a_persisted_origin_that_is_not_the_winner_is_refused(tmp_path):
    evidence = _valid_evidence()
    evidence["scenarios"][0]["persisted_origin"] = LOSER_DEAL
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "persisted origin is not the winning Deal" in result.stderr


def test_more_than_one_customer_with_the_winning_origin_is_refused(tmp_path):
    evidence = _valid_evidence()
    evidence["scenarios"][0]["customer_count_with_origin"] = 2
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "exactly one Customer" in result.stderr


def test_a_missing_or_wrong_http_race_outcome_is_refused(tmp_path):
    evidence = _valid_evidence()
    http_race = next(s for s in evidence["scenarios"] if s["scenario"] == "http_two_concurrent_claims_one_winner")
    http_race["responses"][1]["claimed"] = True
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "exactly one winning HTTP claim" in result.stderr

    evidence = _valid_evidence()
    http_race = next(s for s in evidence["scenarios"] if s["scenario"] == "http_two_concurrent_claims_one_winner")
    http_race.pop("responses")
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "both HTTP claim responses" in result.stderr


def test_an_interrupted_request_that_persisted_anyway_is_refused(tmp_path):
    evidence = _valid_evidence()
    for scenario in evidence["scenarios"]:
        if scenario["scenario"] == "interrupted_request_rolls_back_no_persisted_claim":
            scenario["persisted_origin_after_interruption"] = WINNER_DEAL
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "despite the interrupted request" in result.stderr


def test_a_nonexistent_deal_that_was_persisted_is_refused(tmp_path):
    evidence = _valid_evidence()
    for scenario in evidence["scenarios"]:
        if scenario["scenario"] == "nonexistent_deal_refused":
            scenario["persisted_origin"] = "CRM-DEAL-NOT-EXIST"
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "persisted an origin despite refusing" in result.stderr


def test_missing_or_unverified_cleanup_is_refused(tmp_path):
    evidence = _valid_evidence()
    evidence["cleanup"] = []
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "no cleanup result" in result.stderr

    evidence = _valid_evidence()
    evidence["cleanup"][0]["deleted"] = False
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "did not verify the records were deleted" in result.stderr

    evidence = _valid_evidence()
    evidence["cleanup"][0]["created"] = {}
    result = run_gate(tmp_path, evidence)
    assert result.returncode == 1
    assert "does not name the records" in result.stderr


def test_a_missing_or_failing_or_skipping_junit_report_is_refused(tmp_path):
    report = tmp_path / "agency-origin.xml"
    report.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuite name="live" tests="9" failures="1" errors="0" skipped="0"/>',
        encoding="utf-8",
    )
    result = run_gate(tmp_path, _valid_evidence(), report=report)
    assert result.returncode == 1
    assert "tests failed" in result.stderr

    report.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuite name="live" tests="9" failures="0" errors="0" skipped="2"/>',
        encoding="utf-8",
    )
    result = run_gate(tmp_path, _valid_evidence(), report=report)
    assert result.returncode == 1
    assert "skipped" in result.stderr
    assert "gate stays open" in result.stderr

    result = run_gate(tmp_path, _valid_evidence(), report=tmp_path / "absent.xml")
    assert result.returncode == 1
    assert "no JUnit report" in result.stderr


def test_the_gate_holds_observed_versions_against_the_real_repository_lock(tmp_path):
    """The gate does not trust the evidence's word for the lock: it re-reads the committed lock."""
    locks = _locks()
    evidence = _valid_evidence()
    assert evidence["environment"]["frappe_version"] == locks["frappe"]
    # A drifted lock in the checkout must fail the same way drifted evidence does: the gate reads
    # the lock from the repository, and a checkout whose lock changed changes the comparison.
    tampered = AGENCY / "apps.lock.json"
    original = tampered.read_text(encoding="utf-8")
    try:
        tampered.write_text(original.replace(f'"version": "{locks["frappe"]}"', '"version": "16.66.0"', 1))
        result = run_gate(tmp_path, evidence)
        assert result.returncode == 1
        assert "not the locked '16.66.0'" in result.stderr
    finally:
        tampered.write_text(original, encoding="utf-8")
