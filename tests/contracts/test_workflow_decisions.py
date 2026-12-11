"""Workflow decision handling: the real signal handlers, without a Temporal server.

The full run needs a cluster (not available); these tests exercise the code the workflow executes for
decisions, which is where the approve/reject defect lived.
"""

import pytest

from finance_platform.domain.finance_processes.ap_invoice import (
    ApprovalSignal,
    Decision,
)
from finance_platform.temporal.workflows.ap_invoice import SupplierInvoiceWorkflow


def signal(decision: Decision, approver: str = "youssef", hash_: str = "a" * 64) -> ApprovalSignal:
    return ApprovalSignal(
        approval_id="apr-1", approver_id=approver, payload_hash=hash_, decision=decision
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
    wf.reject(signal(Decision.REJECTED, approver="first"))
    wf.approve(signal(Decision.APPROVED, approver="second"))
    assert wf.decision() == "rejected"
    assert wf._conflicting_decisions is True


def test_a_duplicate_identical_decision_is_harmless():
    wf = SupplierInvoiceWorkflow()
    wf.approve(signal(Decision.APPROVED))
    wf.approve(signal(Decision.APPROVED))
    assert wf.decision() == "approved"
    assert wf._conflicting_decisions is False
