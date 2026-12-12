"""Regression tests for the append-only concurrency evidence writer."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


HARNESS_PATH = (
    Path(__file__).resolve().parents[1]
    / "integration"
    / "test_purchase_invoice_identity_concurrency.py"
)
SPEC = importlib.util.spec_from_file_location("purchase_invoice_concurrency_harness", HARNESS_PATH)
assert SPEC is not None and SPEC.loader is not None
HARNESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HARNESS)

REQUIRED_SCENARIOS = {
    "platform_ensure_vs_platform_ensure",
    "native_document_insert_vs_atomic_ensure",
    "explicit_transaction_rollback",
    "post_rollback_retry",
    "backfill_existing_duplicates",
}


def _worker(connection_id: str) -> dict:
    return {
        "connection_id": connection_id,
        "frappe_version": "15.130.1",
        "database_engine": "mariadb",
        "database_version": "10.11.8-MariaDB",
        "transaction_isolation": "REPEATABLE-READ",
        "innodb_snapshot_isolation": "OFF",
        "runtime_hook_registered": True,
        "runtime_hook_handlers": ["finance_platform_erpnext.identity.reserve_on_validate"],
        "workflow_run_id": "987654321",
        "commit_sha": "a" * 40,
    }


def test_evidence_writer_appends_five_scenarios_as_parseable_json_exactly_once(
    tmp_path, monkeypatch
):
    report = tmp_path / "concurrency-evidence.json"
    run_id = "987654321"
    commit_sha = "a" * 40
    monkeypatch.setenv("FINPLAT_CONCURRENCY_EVIDENCE", str(report))
    monkeypatch.setenv("GITHUB_RUN_ID", run_id)
    monkeypatch.setenv("GITHUB_SHA", commit_sha)

    expected_counts = {
        "platform_ensure_vs_platform_ensure": (1, 1),
        "native_document_insert_vs_atomic_ensure": (1, 1),
        "explicit_transaction_rollback": (0, 0),
        "post_rollback_retry": (1, 1),
        "backfill_existing_duplicates": (2, 0),
    }
    for index, (scenario, counts) in enumerate(expected_counts.items(), start=1):
        invoice_count, reservation_count = counts
        HARNESS._record_concurrency_evidence(
            scenario,
            f"FP-EVIDENCE-{index}",
            [{"outcome": "existing", "name": f"PI-{index:04d}"}],
            [_worker(str(1000 + index)), _worker(str(2000 + index))],
            [f"PI-{index:04d}-{item}" for item in range(invoice_count)],
            [f"RES-{index:04d}-{item}" for item in range(reservation_count)],
        )

    raw = report.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    assert not raw.endswith("\\n")
    parsed = json.loads(raw)
    scenarios = parsed["scenarios"]
    assert len(scenarios) == 5
    assert {item["scenario"] for item in scenarios} == REQUIRED_SCENARIOS
    assert len({item["scenario"] for item in scenarios}) == 5
    assert all(item["workflow_run_id"] == run_id for item in scenarios)
    assert all(item["commit_sha"] == commit_sha for item in scenarios)
    assert all(worker["workflow_run_id"] == run_id for item in scenarios for worker in item["workers"])
    assert all(worker["commit_sha"] == commit_sha for item in scenarios for worker in item["workers"])
    for scenario in scenarios:
        expected = expected_counts[scenario["scenario"]]
        persisted = scenario["persisted"]
        assert (persisted["purchase_invoice_count"], persisted["reservation_count"]) == expected


def test_evidence_writer_refuses_to_replace_corrupt_existing_evidence(tmp_path, monkeypatch):
    report = tmp_path / "concurrency-evidence.json"
    invalid = "{not valid JSON"
    report.write_text(invalid, encoding="utf-8")
    monkeypatch.setenv("FINPLAT_CONCURRENCY_EVIDENCE", str(report))

    with pytest.raises(AssertionError, match="could not persist concurrency evidence"):
        HARNESS._record_concurrency_evidence(
            "platform_ensure_vs_platform_ensure",
            "FP-EVIDENCE-CORRUPT",
            [],
            [_worker("3001")],
            [],
            [],
        )

    assert report.read_text(encoding="utf-8") == invalid


def test_evidence_writer_rejects_duplicate_scenario_names(tmp_path, monkeypatch):
    report = tmp_path / "concurrency-evidence.json"
    monkeypatch.setenv("FINPLAT_CONCURRENCY_EVIDENCE", str(report))
    first = {
        "scenario": "platform_ensure_vs_platform_ensure",
        "bill_no": "FP-FIRST",
        "workflow_run_id": "run",
        "commit_sha": "b" * 40,
    }
    report.write_text(json.dumps({"scenarios": [first]}), encoding="utf-8")

    with pytest.raises(AssertionError, match="already recorded"):
        HARNESS._record_concurrency_evidence(
            "platform_ensure_vs_platform_ensure",
            "FP-SECOND",
            [],
            [_worker("3002")],
            [],
            [],
        )

    assert json.loads(report.read_text(encoding="utf-8"))["scenarios"] == [first]
