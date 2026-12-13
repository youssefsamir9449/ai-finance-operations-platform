"""The post-run gate for the Agency origin race evidence: prove it ran, or say it did not.

The mutating self-hosted job produces two artifacts - the JUnit report and the persisted evidence
JSON. This program re-reads both and refuses every way a run could look like acceptance without
being one: a missing or malformed evidence file, a scenario missing or duplicated, evidence that
belongs to a different run or commit, an observed runtime that does not match the repository's
lock, one winner not proven, the two racing connections not proven independent, a loser reporting
an origin the Site did not persist, more than one Customer carrying the winning origin, or a
cleanup that did not happen. A skipped test never passes this gate.

The observed runtime versions in the evidence are compared against the committed lock files beside
this script - never the other way round: the evidence must be produced from actual observation by
the tests, and this gate is where the observation is held against the contract. The comparison is
exact for Frappe, ERPNext, CRM and the extension, and a prefix match for the MariaDB server string.

Usage:

    python3 agency_origin_evidence_gate.py [--evidence PATH] [--report PATH]

The run identity comes from GITHUB_RUN_ID and GITHUB_SHA in the environment; both default to
"local" for a hand-run acceptance on the bench host, exactly as the tests record them.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
APP_LOCK = HERE / "apps.lock.json"
ENVIRONMENT_LOCK = HERE / "environment.lock.json"

#: Every scenario the live acceptance must have executed, exactly once. This is the authoritative
#: set; the live test module declares the same set and a contract test keeps the two equal.
REQUIRED_SCENARIOS = (
    "two_concurrent_claims_one_winner",
    "repeat_claims_are_idempotent_and_never_overwrite",
    "missing_customer_refused",
    "malformed_deal_refused",
    "nonexistent_deal_refused",
    "unauthorized_caller_refused",
    "interrupted_request_rolls_back_no_persisted_claim",
    "non_transactional_storage_refused",
    "http_endpoint_claims_repeats_and_no_overwrite",
    "http_two_concurrent_claims_one_winner",
)


def fail(message: str) -> None:
    print(f"agency origin evidence gate: {message}", file=sys.stderr)
    raise SystemExit(1)


def _isolation_ok(value: Any) -> bool:
    return str(value or "").replace("-", " ").strip().upper() == "REPEATABLE READ"


def _lock_facts() -> dict[str, str]:
    try:
        apps = json.loads(APP_LOCK.read_text(encoding="utf-8"))
        environment = json.loads(ENVIRONMENT_LOCK.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"the Agency lock files could not be read ({exc}); the observed runtime cannot be compared")
    frappe = apps["bench"]["frappe"]
    by_name = {item["name"]: item for item in apps["apps"]}
    return {
        "frappe": str(frappe["version"]),
        "erpnext": str(by_name["erpnext"]["version"]),
        "crm": str(by_name["crm"]["version"]),
        "extension": str(by_name["finance_platform_staging"]["version"]),
        "mariadb": str(environment["services"]["database"]["version"]),
    }


def _check_environment(evidence: dict[str, Any], locks: dict[str, str], run_id: str, sha: str) -> None:
    observed = evidence.get("environment")
    if not isinstance(observed, dict):
        fail("the evidence records no observed environment; it was not produced by the live test")
    if observed.get("workflow_run_id") != run_id or observed.get("commit_sha") != sha:
        fail("the observed environment does not belong to this run")
    expected = {
        "frappe_version": locks["frappe"],
        "erpnext_version": locks["erpnext"],
        "crm_version": locks["crm"],
        "extension_version": locks["extension"],
    }
    for field, locked in expected.items():
        actual = observed.get(field)
        if actual != locked:
            fail(
                f"the observed {field.replace('_version', '')} is {actual!r}, not the locked "
                f"{locked!r}"
            )
    engine = observed.get("database_engine")
    if engine != "mariadb":
        fail(f"the observed database engine is {engine!r}, not MariaDB")
    db_version = str(observed.get("database_version") or "")
    if not db_version.startswith(locks["mariadb"]):
        fail(
            f"the observed MariaDB server version {db_version!r} does not match the locked "
            f"{locks['mariadb']!r}"
        )
    if str(observed.get("tabcustomer_engine") or "").lower() != "innodb":
        fail(f"tabCustomer is stored with {observed.get('tabcustomer_engine')!r}, not InnoDB")
    if not _isolation_ok(observed.get("transaction_isolation")):
        fail(f"the observed transaction isolation is {observed.get('transaction_isolation')!r}")


def _check_worker(worker: Any, locks: dict[str, str], scenario: str) -> str:
    if not isinstance(worker, dict):
        fail(f"{scenario} has malformed worker evidence")
    if worker.get("database_engine") != "mariadb":
        fail(f"{scenario} did not run against MariaDB")
    if not _isolation_ok(worker.get("transaction_isolation")):
        fail(f"{scenario} did not prove REPEATABLE READ: {worker.get('transaction_isolation')!r}")
    if worker.get("frappe_version") != locks["frappe"]:
        fail(
            f"{scenario} did not run on the locked Frappe {locks['frappe']!r}: "
            f"{worker.get('frappe_version')!r}"
        )
    connection_id = str(worker.get("connection_id") or "")
    if not connection_id:
        fail(f"{scenario} recorded no MariaDB connection id")
    return connection_id


def _check_scenario(item: Any, locks: dict[str, str], run_id: str, sha: str) -> None:
    if not isinstance(item, dict):
        fail("the evidence contains a malformed scenario record")
    name = str(item.get("scenario") or "")
    if not name:
        fail("the evidence contains a scenario without a name")
    if item.get("workflow_run_id") != run_id or item.get("commit_sha") != sha:
        fail(f"{name} evidence does not belong to this run")

    if name == "two_concurrent_claims_one_winner":
        workers = item.get("workers") or []
        if not isinstance(workers, list) or len(workers) != 2:
            fail(f"{name} must record exactly two racing workers")
        ids = [_check_worker(worker, locks, name) for worker in workers]
        if len(set(ids)) != 2:
            fail(f"{name} must prove two independent MariaDB connections: {ids!r}")
        answers = item.get("answers") or []
        if not isinstance(answers, list) or len(answers) != 2:
            fail(f"{name} must record both claim responses")
        claimed = [answer for answer in answers if isinstance(answer, dict) and answer.get("claimed") is True]
        if len(claimed) != 1 or len([a for a in answers if isinstance(a, dict) and a.get("claimed") is False]) != 1:
            fail(f"{name} must record exactly one winning and one losing response")
        persisted = item.get("persisted_origin")
        if item.get("winner_deal") != persisted:
            fail(f"{name} persisted origin is not the winning Deal")
        if any(answer.get("crm_deal") != persisted for answer in answers if isinstance(answer, dict)):
            fail(f"{name} a racing request reported an origin other than the persisted winner")
        if item.get("customer_count_with_origin") != 1:
            fail(f"{name} left more or fewer than exactly one Customer with the origin")

    if name == "http_two_concurrent_claims_one_winner":
        answers = item.get("responses") or []
        if not isinstance(answers, list) or len(answers) != 2:
            fail(f"{name} must record both HTTP claim responses")
        claimed = [answer for answer in answers if isinstance(answer, dict) and answer.get("claimed") is True]
        if len(claimed) != 1:
            fail(f"{name} must record exactly one winning HTTP claim")
        persisted = item.get("persisted_origin")
        if item.get("winner_deal") != persisted:
            fail(f"{name} persisted origin is not the winning HTTP Deal")
        if any(answer.get("crm_deal") != persisted for answer in answers if isinstance(answer, dict)):
            fail(f"{name} an HTTP racing request reported an origin other than the persisted winner")
        if item.get("customer_count_with_origin") != 1:
            fail(f"{name} left more or fewer than exactly one Customer with the origin")

    if name == "http_endpoint_claims_repeats_and_no_overwrite":
        if item.get("first_claim") != item.get("persisted_origin") or not item.get("persisted_origin"):
            fail(f"{name} did not record a first claim that became the persisted origin")
        attempts = [str(value) for value in (item.get("attempts") or [])]
        if len(attempts) != 3 or attempts[0] != attempts[1] or attempts[1] == attempts[2]:
            fail(f"{name} must record a same-Deal repeat and a different-Deal attempt")

    if name == "repeat_claims_are_idempotent_and_never_overwrite":
        attempts = [str(value) for value in (item.get("attempts") or [])]
        if len(attempts) != 3 or attempts[0] != attempts[1] or attempts[1] == attempts[2]:
            fail(f"{name} must record a same-Deal repeat and a different-Deal attempt")
        if not item.get("persisted_origin"):
            fail(f"{name} did not persist the first claim it verified")

    if name == "interrupted_request_rolls_back_no_persisted_claim":
        if item.get("persisted_origin_after_interruption") != "":
            fail(f"{name} persisted a claim despite the interrupted request")

    if name == "nonexistent_deal_refused":
        refused = str(item.get("refused_deal") or "")
        if not refused:
            fail(f"{name} did not record the nonexistent Deal it refused")
        if item.get("persisted_origin") != "":
            fail(f"{name} persisted an origin despite refusing the nonexistent Deal")

    if name in ("missing_customer_refused", "malformed_deal_refused", "unauthorized_caller_refused"):
        if item.get("persisted_origin") not in ("", None):
            fail(f"{name} persisted an origin despite the refusal")


def _check_cleanup(evidence: dict[str, Any]) -> None:
    cleanup = evidence.get("cleanup")
    if not isinstance(cleanup, list) or not cleanup:
        fail("the evidence records no cleanup result; the disposable records' fate is unproven")
    entries = {}
    for entry in cleanup:
        if not isinstance(entry, dict) or not entry.get("scenario"):
            fail("the cleanup evidence contains a malformed record")
        if entry.get("deleted") is not True:
            fail(f"{entry.get('scenario')!r} cleanup did not verify the records were deleted")
        entries[str(entry["scenario"])] = entry
    for scenario in REQUIRED_SCENARIOS:
        entry = entries.get(scenario)
        if entry is None:
            continue
        created = entry.get("created") or {}
        if not created:
            fail(f"the cleanup record for {scenario} does not name the records it deleted")


def _check_report(report_path: Path) -> None:
    if not report_path.is_file():
        fail("the requested Agency origin race produced no JUnit report")
    try:
        root = ET.parse(report_path).getroot()
    except ET.ParseError as exc:
        fail(f"the JUnit report is malformed: {exc}")
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    if not suites:
        fail("the requested Agency origin race produced an empty JUnit report")
    tests = sum(int(suite.get("tests") or 0) for suite in suites)
    skipped = sum(int(suite.get("skipped") or 0) for suite in suites)
    failures = sum(int(suite.get("failures") or 0) + int(suite.get("errors") or 0) for suite in suites)
    print(f"tests={tests} failures={failures} skipped={skipped}")
    if failures:
        fail("the Agency origin race tests failed")
    if skipped:
        fail(
            "the Agency origin race tests skipped: the requested mutating checks did not execute "
            "against the disposable Site. This gate stays open."
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--evidence", default="agency-origin-evidence.json")
    parser.add_argument("--report", default="agency-origin.xml")
    args = parser.parse_args()

    run_id = os.environ.get("GITHUB_RUN_ID", "local")
    sha = os.environ.get("GITHUB_SHA", "local")
    evidence_path = Path(args.evidence)
    if not evidence_path.is_file():
        fail("the requested Agency origin race produced no persisted evidence; it did not run")
    try:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        fail(f"the Agency origin evidence is malformed: {exc}")
    if not isinstance(evidence, dict):
        fail("the Agency origin evidence is malformed")

    locks = _lock_facts()
    _check_environment(evidence, locks, run_id, sha)

    scenarios = evidence.get("scenarios")
    if not isinstance(scenarios, list) or len(scenarios) != len(REQUIRED_SCENARIOS):
        fail(f"Agency origin evidence must contain exactly {len(REQUIRED_SCENARIOS)} scenario records")
    observed = [item.get("scenario") if isinstance(item, dict) else None for item in scenarios]
    if set(observed) != set(REQUIRED_SCENARIOS) or len(set(observed)) != len(REQUIRED_SCENARIOS):
        fail("Agency origin evidence must contain each required scenario exactly once")
    for item in scenarios:
        _check_scenario(item, locks, run_id, sha)

    _check_cleanup(evidence)
    _check_report(Path(args.report))
    print(
        "agency origin evidence gate: every required scenario ran on the locked runtime, exactly "
        "one origin won in each race, and the disposable records were deleted"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
