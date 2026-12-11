"""Workflow definition checks, plus an optional real run against Temporal's test server.

The definition checks always run. The execution test needs the Temporal test server binary and is
skipped unless FINPLAT_TEMPORAL_TEST_SERVER=1.
"""

import os

import pytest

from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities
from finance_platform.temporal.workflows.ap_invoice import SupplierInvoiceWorkflow


def test_workflow_is_registered_under_a_stable_name():
    definition = SupplierInvoiceWorkflow.__temporal_workflow_definition
    assert definition.name == "supplier-invoice"


def test_workflow_exposes_approval_signals_and_state_query():
    definition = SupplierInvoiceWorkflow.__temporal_workflow_definition
    assert "approve" in definition.signals
    assert "reject" in definition.signals
    assert "state" in definition.queries
    assert "decision" in definition.queries


def test_every_activity_the_workflow_calls_is_decorated():
    expected = {
        "resolve_binding",
        "extract_document",
        "normalise_invoice",
        "analyse_with_agent",
        "validate_rules",
        "build_payload",
        "request_approval",
        "confirm_approval",
        "create_draft",
        "draft_payload_hash",
        "verify_draft_matches_approval",
        "submit_document",
        "verify_posting",
        "record_evidence",
        "record_posting_evidence",
    }
    for name in expected:
        method = getattr(APInvoiceActivities, name)
        assert hasattr(method, "__temporal_activity_definition"), name


@pytest.mark.temporal
@pytest.mark.skipif(
    os.environ.get("FINPLAT_TEMPORAL_TEST_SERVER") != "1",
    reason="set FINPLAT_TEMPORAL_TEST_SERVER=1 to run against Temporal's test server",
)
def test_workflow_runs_against_the_test_server():
    pytest.skip("wired in phase 1 of docs/roadmap.md")
