"""WF-02 accounts payable workflow.

The workflow orchestrates. It performs no I/O, computes no money and never approves anything: every
external effect is an activity, and every monetary value comes from deterministic code.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from finance_platform.domain.finance_processes.ap_invoice import (
        APInvoiceRequest,
        APInvoiceResult,
        ApprovalSignal,
        DraftInfo,
        ProcessState,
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
        self._approval_id: str | None = None

    # -- signals ---------------------------------------------------------
    @workflow.signal
    def approve(self, signal: ApprovalSignal) -> None:
        if self._decision is None:
            self._decision = signal

    @workflow.signal
    def reject(self, signal: ApprovalSignal) -> None:
        if self._decision is None:
            self._decision = signal

    # -- queries ---------------------------------------------------------
    @workflow.query
    def state(self) -> str:
        return self._state.value

    @workflow.query
    def approval_id(self) -> str | None:
        return self._approval_id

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
        await workflow.execute_activity(
            APInvoiceActivities.extract_document,
            request,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=_EXTERNAL,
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
        current_hash = payload_hash(approval_subject(payload))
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
        submission_hash = await workflow.execute_activity(
            APInvoiceActivities.draft_payload_hash,
            args=[request, payload, draft.document_name],
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=_FAST,
        )
        if submission_hash != decision.payload_hash:
            self._state = ProcessState.APPROVAL_INVALIDATED
            return APInvoiceResult(
                process_id=request.process_id,
                state=self._state,
                approval_id=self._approval_id,
                erpnext_document=draft.document_name,
                detail="draft payload differs from the approved payload; not submitted",
            )

        self._state = ProcessState.SUBMITTING
        # No automatic retry: a lost submit response is ambiguous, so verify before deciding.
        submitted = await workflow.execute_activity(
            APInvoiceActivities.submit_document,
            args=[request, payload, draft.document_name],
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(maximum_attempts=1),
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
                erpnext_document=submitted.document_name,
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
            erpnext_document=submitted.document_name,
            verification=verification,
            evidence_root=evidence_root,
            detail=verification.detail,
        )
