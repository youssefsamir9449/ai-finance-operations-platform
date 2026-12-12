"""WF-02 accounts payable workflow.

The workflow orchestrates. It performs no I/O, computes no money and never approves anything: every
external effect is an activity, every monetary value comes from deterministic code, and every
authorization decision is taken from the authoritative approval store rather than from a signal.

A signal carries a pointer to a recorded decision, nothing more. The workflow asks an activity to
load that record and verify it belongs to this exact workflow instance, process, customer, Site,
legal entity, Company and payload; the submit activity then revalidates all of it again at the
boundary, because a correct order here is not a control if the activity can be reached another way.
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
        Decision,
        DecisionReference,
        DraftInfo,
        ProcessState,
        SubmitOutcome,
        SupplierInvoicePayload,
        ValidationSummary,
    )
    from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities

DEFAULT_APPROVAL_TIMEOUT = timedelta(hours=72)

_FAST = RetryPolicy(maximum_attempts=3)
_EXTERNAL = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=2))
_NO_RETRY = RetryPolicy(maximum_attempts=1)

#: Activity failure types that mean "the approval no longer authorizes this posting".
_AUTHORIZATION_FAILURES = frozenset(
    {
        "ApprovalRequired",
        "ApprovalExpired",
        "ApprovalRejected",
        "ApprovalOwnershipMismatch",
        "ApprovalAlreadyConsumed",
        "ApprovalNotFound",
        "NotAuthorizedToApprove",
        "PayloadChanged",
        "ConcurrentModification",
        "UnrepresentableDocument",
        "InvalidTransition",
        "ScopeViolation",
        "ApprovalFinalizationFailed",
    }
)


@workflow.defn(name="supplier-invoice")
class SupplierInvoiceWorkflow:
    """One supplier invoice, from document to verified posting."""

    def __init__(self) -> None:
        self._state = ProcessState.RECEIVED
        self._reference: DecisionReference | None = None
        self._conflicting_decisions = False
        self._approval_id: str | None = None
        self._workflow_id: str | None = None

    # -- signals ---------------------------------------------------------
    @workflow.signal
    def approve(self, reference: DecisionReference) -> None:
        """Record a pointer to an approval decision. The decision itself is verified elsewhere."""
        self._record(reference, expected=Decision.APPROVED)

    @workflow.signal
    def reject(self, reference: DecisionReference) -> None:
        """Record a pointer to a rejection. A rejection is terminal."""
        self._record(reference, expected=Decision.REJECTED)

    def _record(self, reference: DecisionReference, *, expected: Decision) -> None:
        if reference.decision is not expected:
            # The signal name and the decision disagree: refuse it rather than guess.
            return
        if self._reference is None:
            self._reference = reference
            return
        if self._reference.decision is not reference.decision:
            # A second, different decision cannot rewrite the first.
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
        return self._reference.decision.value if self._reference else None

    # -- run -------------------------------------------------------------
    @workflow.run
    async def run(self, request: APInvoiceRequest) -> APInvoiceResult:
        self._workflow_id = workflow.info().workflow_id

        await workflow.execute_activity(
            APInvoiceActivities.resolve_binding,
            args=[request],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_FAST,
        )

        self._state = ProcessState.EXTRACTING
        extraction = await workflow.execute_activity(
            APInvoiceActivities.extract_document,
            args=[request],
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=_EXTERNAL,
        )

        self._state = ProcessState.EXTRACTED
        try:
            normalised = await workflow.execute_activity(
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
            args=[request],
            start_to_close_timeout=timedelta(minutes=10),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )

        self._state = ProcessState.VALIDATED
        validation: ValidationSummary = await workflow.execute_activity(
            APInvoiceActivities.validate_rules,
            args=[request, normalised],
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
            args=[request, normalised],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_FAST,
        )

        self._state = ProcessState.AWAITING_APPROVAL
        approval = await workflow.execute_activity(
            APInvoiceActivities.request_approval,
            args=[request, payload, self._workflow_id],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_FAST,
        )
        self._approval_id = approval.approval_id

        try:
            await workflow.wait_condition(
                lambda: self._reference is not None,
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

        reference = self._reference
        assert reference is not None

        # The signal is a pointer only: load the authoritative record and check it belongs here.
        check = await workflow.execute_activity(
            APInvoiceActivities.load_approval,
            args=[request, reference, self._workflow_id],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_FAST,
        )
        if check.status == "invalid":
            self._state = ProcessState.APPROVAL_INVALIDATED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                detail=check.detail,
            )
        if check.rejected or reference.decision is Decision.REJECTED:
            # Terminal. Nothing below this line runs, and no draft is ever created.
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
        if check.status == "expired":
            self._state = ProcessState.APPROVAL_EXPIRED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                detail="the approval expired before it was used",
            )
        if not check.approved:
            self._state = ProcessState.APPROVAL_INVALIDATED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                detail=f"the approval is {check.status}, not usable",
            )

        self._state = ProcessState.APPROVED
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
            args=[request, self._approval_id, draft.document_name, self._workflow_id],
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
        # document back and reports what actually happened. The activity also revalidates the
        # approval itself; this workflow's checks are not what protects the posting.
        try:
            outcome: SubmitOutcome = await workflow.execute_activity(
                APInvoiceActivities.submit_document,
                args=[request, self._approval_id, draft.document_name, self._workflow_id],
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=_NO_RETRY,
            )
            if outcome.status == "still_draft":
                # Controlled retry: the draft still matches the approved snapshot and the claim is
                # held by the same operation, so this is the same business attempt.
                outcome = await workflow.execute_activity(
                    APInvoiceActivities.submit_document,
                    args=[request, self._approval_id, draft.document_name, self._workflow_id],
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=_NO_RETRY,
                )
        except ActivityError as error:
            failure = _authorization_failure(error)
            if failure is None:
                raise
            self._state = (
                ProcessState.REJECTED
                if failure == "ApprovalRejected"
                else ProcessState.APPROVAL_INVALIDATED
            )
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                erpnext_document=draft.document_name,
                detail=f"submission refused by the approval boundary: {failure}",
            )

        if outcome.status in ("ambiguous", "still_draft"):
            self._state = ProcessState.SUBMISSION_AMBIGUOUS
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                erpnext_document=draft.document_name,
                detail=f"submission outcome unknown: {outcome.detail}",
            )
        if outcome.status in ("previously_submitted", "cancelled"):
            self._state = ProcessState.DISCREPANCY
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                erpnext_document=draft.document_name,
                detail=(
                    "the document was already submitted or cancelled before this operation was "
                    "authorized; the platform cannot attribute it to itself"
                ),
            )
        self._state = ProcessState.SUBMITTED

        verification = await workflow.execute_activity(
            APInvoiceActivities.verify_posting,
            args=[request, payload, draft.document_name, self._approval_id],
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
            args=[request, payload, verification, self._approval_id],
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


def _authorization_failure(error: ActivityError) -> str | None:
    """The approval-boundary failure type behind an activity error, if that is what it was."""
    cause = getattr(error, "cause", None)
    name = getattr(cause, "type", None) or type(cause).__name__
    return name if name in _AUTHORIZATION_FAILURES else None
