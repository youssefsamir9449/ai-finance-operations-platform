"""Workflow definition checks.

These assert the surface the workflow exposes: its registered name, its signals and queries, and that
every activity it calls is a decorated activity. Executing it needs a Temporal server, which is a
phase-1 item rather than a test that skips everywhere.
"""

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
        "load_approval",
        "create_draft",
        "verify_draft_matches_approval",
        "submit_document",
        "verify_posting",
        "record_evidence",
        "record_posting_evidence",
    }
    for name in expected:
        method = getattr(APInvoiceActivities, name)
        assert hasattr(method, "__temporal_activity_definition"), name


def test_the_workflow_declares_the_signal_and_query_surface_it_uses():
    definition = SupplierInvoiceWorkflow.__temporal_workflow_definition
    assert set(definition.signals) == {"approve", "reject"}
    assert {"state", "approval_id", "decision"} <= set(definition.queries)


# Executing the workflow needs Temporal's test server binary, which is not installed here and is not
# in CI. Rather than keep a test that is skipped in every environment, the gap is stated where it
# belongs: phase 1 of docs/roadmap.md, and the "not executed against a Temporal server" row in
# docs/vertical-slice-ap-invoice.md. The definition checks above run everywhere.
