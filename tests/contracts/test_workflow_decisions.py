"""Workflow decision handling: the real signal handlers, without a Temporal server.

The full run needs a cluster (not available); these tests exercise the code the workflow executes for
decisions, which is where the approve/reject defect lived.
"""

import pytest

from finance_platform.domain.finance_processes.ap_invoice import (
    Decision,
    DecisionReference,
)
from finance_platform.temporal.workflows.ap_invoice import SupplierInvoiceWorkflow


def signal(
    decision: Decision, approval_id: str = "apr-1", decision_ref: str = "ref-1"
) -> DecisionReference:
    """A signal carries a pointer to a recorded decision, and no identity."""
    return DecisionReference(
        approval_id=approval_id, decision=decision, decision_ref=decision_ref
    )


def test_an_approval_is_recorded_as_an_approval():
    wf = SupplierInvoiceWorkflow()
    wf.approve(signal(Decision.APPROVED))
    assert wf.decision() == "approved"


def test_a_rejection_is_recorded_as_a_rejection():
    wf = SupplierInvoiceWorkflow()
    wf.reject(signal(Decision.REJECTED))
    assert wf.decision() == "rejected"


def test_a_rejection_sent_to_the_approve_signal_is_refused():
    wf = SupplierInvoiceWorkflow()
    wf.approve(signal(Decision.REJECTED))
    assert wf.decision() is None


def test_an_approval_sent_to_the_reject_signal_is_refused():
    wf = SupplierInvoiceWorkflow()
    wf.reject(signal(Decision.APPROVED))
    assert wf.decision() is None


def test_the_first_decision_wins_and_a_conflict_is_flagged():
    wf = SupplierInvoiceWorkflow()
    wf.reject(signal(Decision.REJECTED))
    wf.approve(signal(Decision.APPROVED, decision_ref="ref-2"))
    assert wf.decision() == "rejected"
    assert wf._conflicting_decisions is True


def test_a_duplicate_identical_decision_is_harmless():
    wf = SupplierInvoiceWorkflow()
    wf.approve(signal(Decision.APPROVED))
    wf.approve(signal(Decision.APPROVED))
    assert wf.decision() == "approved"
    assert wf._conflicting_decisions is False


def test_a_signal_for_another_approval_is_only_a_pointer():
    wf = SupplierInvoiceWorkflow()
    wf.approve(signal(Decision.APPROVED, approval_id="apr-other"))
    assert wf._reference is not None
    assert wf._reference.approval_id == "apr-other"
