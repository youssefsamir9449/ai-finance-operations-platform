"""WF-02 accounts payable workflow.

The workflow orchestrates. It performs no I/O, computes no money and never approves anything: every
external effect is an activity, and every monetary value comes from deterministic code.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from finance_platform.domain.finance_processes.ap_invoice import (
        APInvoiceRequest,
        APInvoiceResult,
        ApprovalSignal,
        Decision,
        DraftInfo,
        ProcessState,
        SubmitOutcome,
        SupplierInvoicePayload,
        ValidationSummary,
        approval_subject,
    )
    from finance_platform.domain.ids import payload_hash
    from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities

DEFAULT_APPROVAL_TIMEOUT = timedelta(hours=72)

_FAST = RetryPolicy(maximum_attempts=3)
_EXTERNAL = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=2))


@workflow.defn(name="supplier-invoice")
class SupplierInvoiceWorkflow:
    """One supplier invoice, from document to verified posting."""

    def __init__(self) -> None:
        self._state = ProcessState.RECEIVED
        self._decision: ApprovalSignal | None = None
        self._decision_source: str | None = None
        self._conflicting_decisions = False
        self._approval_id: str | None = None

    # -- signals ---------------------------------------------------------
    @workflow.signal
    def approve(self, signal: ApprovalSignal) -> None:
        """Record an approval. A rejection, a duplicate or a conflicting decision is refused."""
        self._record_decision(signal, expected=Decision.APPROVED)

    @workflow.signal
    def reject(self, signal: ApprovalSignal) -> None:
        """Record a rejection. A rejection is terminal and never becomes an approval."""
        self._record_decision(signal, expected=Decision.REJECTED)

    def _record_decision(self, signal: ApprovalSignal, *, expected: Decision) -> None:
        if signal.decision is not expected:
            # The signal name and the decision disagree: refuse it rather than guess.
            return
        if self._decision is None:
            self._decision = signal
            self._decision_source = "signal"
            return
        # A second, different decision cannot rewrite the first.
        if self._decision.decision is not signal.decision:
            self._conflicting_decisions = True

    # -- queries ---------------------------------------------------------
    @workflow.query
    def state(self) -> str:
        return self._state.value

    @workflow.query
    def approval_id(self) -> str | None:
        return self._approval_id

    @workflow.query
    def decision(self) -> str | None:
        return self._decision.decision.value if self._decision else None

    # -- run -------------------------------------------------------------
    @workflow.run
    async def run(self, request: APInvoiceRequest) -> APInvoiceResult:
        binding = await workflow.execute_activity(
            APInvoiceActivities.resolve_binding,
            request,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_FAST,
        )

        self._state = ProcessState.EXTRACTING
        extraction = await workflow.execute_activity(
            APInvoiceActivities.extract_document,
            request,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=_EXTERNAL,
        )

        self._state = ProcessState.EXTRACTED
        try:
            await workflow.execute_activity(
                APInvoiceActivities.normalise_invoice,
                args=[request, extraction],
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=_FAST,
            )
        except ActivityError:
            # The extraction did not corroborate a required field: a human decides, not the flow.
            self._state = ProcessState.NEEDS_REVIEW
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                detail="extraction could not be corroborated; human review required",
            )

        self._state = ProcessState.ANALYSING
        await workflow.execute_activity(
            APInvoiceActivities.analyse_with_agent,
            request,
            start_to_close_timeout=timedelta(minutes=10),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )

        self._state = ProcessState.VALIDATED
        validation: ValidationSummary = await workflow.execute_activity(
            APInvoiceActivities.validate_rules,
            request,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_FAST,
        )
        if not validation.passed:
            await workflow.execute_activity(
                APInvoiceActivities.record_evidence,
                args=[request, "validation_failed", ",".join(validation.failed_rules())],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=_FAST,
            )
            self._state = ProcessState.VALIDATION_FAILED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                detail="failed rules: " + ", ".join(validation.failed_rules()),
            )

        payload: SupplierInvoicePayload = await workflow.execute_activity(
            APInvoiceActivities.build_payload,
            request,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_FAST,
        )
        # The workflow cannot authenticate a human; the identity below comes from the approval
        # interface and is verified there. Marked unimplemented in docs/security/authorization-model.md.

        self._state = ProcessState.AWAITING_APPROVAL
        approval = await workflow.execute_activity(
            APInvoiceActivities.request_approval,
            args=[request, payload],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_FAST,
        )
        self._approval_id = approval.approval_id

        try:
            await workflow.wait_condition(
                lambda: self._decision is not None,
                timeout=DEFAULT_APPROVAL_TIMEOUT,
            )
        except asyncio.TimeoutError:
            self._state = ProcessState.APPROVAL_EXPIRED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                detail="no decision within the approval window",
            )

        decision = self._decision
        assert decision is not None

        # A rejection is terminal. It never reaches the draft or the submit path.
        if decision.decision is Decision.REJECTED:
            await workflow.execute_activity(
                APInvoiceActivities.confirm_approval,
                args=[request, payload, decision],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=_FAST,
            )
            self._state = ProcessState.REJECTED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                detail="rejected by the approver",
            )

        if self._conflicting_decisions:
            self._state = ProcessState.APPROVAL_INVALIDATED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                detail="conflicting decisions were received; the approval cannot be relied on",
            )

        current_hash = payload_hash(approval_subject(payload, process_id=request.process_id))
        if decision.payload_hash != current_hash:
            self._state = ProcessState.APPROVAL_INVALIDATED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                detail="approval did not match the current payload; a new approval is required",
            )

        self._state = ProcessState.APPROVED
        approved = await workflow.execute_activity(
            APInvoiceActivities.confirm_approval,
            args=[request, payload, decision],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_FAST,
        )
        if not approved:
            self._state = ProcessState.REJECTED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                detail="approval was rejected",
            )

        self._state = ProcessState.DRAFTING
        draft: DraftInfo = await workflow.execute_activity(
            APInvoiceActivities.create_draft,
            args=[request, payload],
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=_EXTERNAL,
        )
        self._state = ProcessState.DRAFT_CREATED

        # The payload that will be submitted is the one ERPNext returned for the draft.
        comparison = await workflow.execute_activity(
            APInvoiceActivities.verify_draft_matches_approval,
            args=[request, payload, draft.document_name],
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=_FAST,
        )
        if comparison != "matches":
            self._state = ProcessState.APPROVAL_INVALIDATED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                erpnext_document=draft.document_name,
                detail=f"draft differs from the approved snapshot: {comparison}",
            )

        self._state = ProcessState.SUBMITTING
        # No automatic retry: a lost submit response is ambiguous, so the activity reads the
        # document back and reports what actually happened.
        outcome: SubmitOutcome = await workflow.execute_activity(
            APInvoiceActivities.submit_document,
            args=[request, payload, draft.document_name],
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        if outcome.status == "still_draft":
            # Controlled retry: the draft still matches the approved snapshot, so the same
            # business identity may submit again exactly once.
            outcome = await workflow.execute_activity(
                APInvoiceActivities.submit_document,
                args=[request, payload, draft.document_name],
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        if outcome.status == "ambiguous" or outcome.status == "still_draft":
            self._state = ProcessState.SUBMISSION_AMBIGUOUS
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                erpnext_document=draft.document_name,
                detail=f"submission outcome unknown: {outcome.detail}",
            )
        if outcome.status == "cancelled":
            self._state = ProcessState.DISCREPANCY
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                erpnext_document=draft.document_name,
                detail="the document is cancelled; a human must review it",
            )
        self._state = ProcessState.SUBMITTED

        verification = await workflow.execute_activity(
            APInvoiceActivities.verify_posting,
            args=[request, payload, draft.document_name],
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(maximum_attempts=5),
        )
        if not verification.verified:
            self._state = ProcessState.FAILED_VERIFICATION
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                erpnext_document=draft.document_name,
                verification=verification,
                detail=verification.detail,
            )

        evidence_root = await workflow.execute_activity(
            APInvoiceActivities.record_posting_evidence,
            args=[request, payload, verification],
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=_FAST,
        )
        self._state = ProcessState.VERIFIED
        return APInvoiceResult(
            process_id=request.process_id,
            state=self._state,
            approval_id=self._approval_id,
            erpnext_document=draft.document_name,
            verification=verification,
            evidence_root=evidence_root,
            detail=verification.detail,
        )
