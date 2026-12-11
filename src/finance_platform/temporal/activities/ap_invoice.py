"""Activities for WF-02.

Each activity is a thin, typed step: it applies the platform's rules, calls one adapter, and
records evidence. Business decisions (does this pass, may this be submitted) are made from the
returned values, not inside the adapter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol

from temporalio import activity
from temporalio.exceptions import ApplicationError

from finance_platform.domain.approvals import (
    ApprovalDecision,
    ApprovalGate,
    ApprovalState,
    ApprovalStatus,
)
from finance_platform.domain.evidence import EvidenceLog
from finance_platform.domain.finance_processes.extraction import (
    ExtractionIncomplete,
    NormalizedInvoice,
    normalise_extraction,
)
from finance_platform.domain.finance_processes.ap_invoice import (
    AgentAnalysis,
    Decision,
    APInvoiceRequest,
    ApprovalInfo,
    ApprovalSignal,
    DocumentReceipt,
    DraftInfo,
    ExtractedDocument,
    PostingVerification,
    SiteBindingInfo,
    SubmitOutcome,
    SupplierInvoicePayload,
    ValidationResult,
    ValidationSummary,
    approval_subject,
    draft_matches_approval,
    erpnext_material_projection,
)
from finance_platform.domain.ids import idempotency_key, payload_hash
from finance_platform.domain.integration_mappings import ClientRegistry, resolve_site
from finance_platform.domain.policies import (
    ValidationContext,
    ValidationPolicy,
    validate_supplier_invoice,
)
from finance_platform.integrations.base import ExternalServiceError, TransientError, VerificationError
from finance_platform.integrations.erpnext.client import ErpNextClient
from finance_platform.integrations.euron.client import AgentRun, EuronClient
from finance_platform.logging import get_logger
from finance_platform.security.context import ActorKind
from finance_platform.storage import ObjectStore

log = get_logger("finance_platform.activities.ap_invoice")

PURCHASE_INVOICE = "Purchase Invoice"


class Extractor(Protocol):
    def convert(self, data: bytes, *, filename: str) -> ExtractedDocument: ...


@dataclass
class APInvoiceActivities:
    """Dependency container plus the activity methods Temporal registers."""

    registry: ClientRegistry
    extractor: Extractor
    euron_factory: Callable[[str], tuple[EuronClient, str]]
    erpnext_factory: Callable[[SiteBindingInfo], ErpNextClient]
    approvals: ApprovalGate
    store: ObjectStore
    validation_context: Callable[[APInvoiceRequest], ValidationContext] = lambda _r: ValidationContext()
    policy: ValidationPolicy = field(default_factory=ValidationPolicy)
    _evidence: dict[str, EvidenceLog] = field(default_factory=dict)

    # -- helpers ---------------------------------------------------------
    def _evidence_log(self, request: APInvoiceRequest) -> EvidenceLog:
        log_ = self._evidence.get(request.process_id)
        if log_ is None:
            log_ = EvidenceLog(
                customer_id=request.customer_id,
                process_id=request.process_id,
                correlation_id=request.correlation_id,
            )
            self._evidence[request.process_id] = log_
        return log_

    def _binding(self, request: APInvoiceRequest) -> SiteBindingInfo:
        record, entity = resolve_site(self.registry, request.customer_id, request.legal_entity)
        return SiteBindingInfo(
            customer_id=request.customer_id,
            site=record.site.site_name,
            site_base_url=record.site.base_url,
            secret_path=record.site.secret_path,
            company=entity.name,
            company_currency=entity.currency,
        )

    def _erpnext(self, request: APInvoiceRequest) -> ErpNextClient:
        return self.erpnext_factory(self._binding(request))

    def _euron(self, request: APInvoiceRequest) -> tuple[EuronClient, str]:
        """Resolve this customer's own Euron project client and agent, never a shared default."""
        record = self.registry.get(request.customer_id)
        client, agent_id = self.euron_factory(request.customer_id)
        if agent_id not in record.euron.agent_ids:
            raise VerificationError(
                f"agent {agent_id} is not provisioned for customer {request.customer_id}"
            )
        return client, agent_id

    # -- activities ------------------------------------------------------
    @activity.defn
    def resolve_binding(self, request: APInvoiceRequest) -> SiteBindingInfo:
        binding = self._binding(request)
        self._evidence_log(request).append(
            "binding_resolved",
            source_system="platform",
            source_ref=binding.site,
            payload_hash=payload_hash(binding.model_dump()),
        )
        return binding

    @activity.defn
    def extract_document(self, request: APInvoiceRequest) -> ExtractedDocument:
        data = self.store.get(request.document.object_key)
        extraction = self.extractor.convert(data, filename=request.document.filename)
        self._evidence_log(request).append(
            "document_extracted",
            source_system=extraction.engine,
            source_ref=extraction.source_sha256,
            payload_hash=payload_hash(
                {"sha256": extraction.source_sha256, "pages": extraction.page_count}
            ),
            detail={"engine_version": extraction.engine_version},
        )
        return extraction

    @activity.defn
    def normalise_invoice(
        self, request: APInvoiceRequest, extraction: ExtractedDocument
    ) -> NormalizedInvoice:
        """Turn extraction output into typed finance fields, or refuse and send it to a human."""
        declared = {
            "supplier_ref": request.supplier_ref,
            "supplier_invoice_number": request.supplier_invoice_number,
            "invoice_date": request.invoice_date.isoformat(),
            "currency": request.currency,
            "net_total": format(request.net_total, "f"),
            "tax_total": format(request.tax_total, "f"),
            "grand_total": format(request.grand_total, "f"),
        }
        try:
            normalised = normalise_extraction(extraction, declared=declared)
        except ExtractionIncomplete as exc:
            self._evidence_log(request).append(
                "extraction_incomplete",
                source_system=extraction.engine,
                source_ref=extraction.source_sha256,
                payload_hash=payload_hash({"error": str(exc)}),
                detail={"detail": str(exc)},
            )
            raise ApplicationError(
                str(exc), type="ExtractionIncomplete", non_retryable=True
            ) from exc
        self._evidence_log(request).append(
            "extraction_normalised",
            source_system=extraction.engine,
            source_ref=extraction.source_sha256,
            payload_hash=payload_hash(normalised.__dict__ | {"fields": [f.field for f in normalised.fields]}),
            detail={"engine_version": extraction.engine_version, "fields": len(normalised.fields)},
        )
        return normalised

    @activity.defn
    def analyse_with_agent(self, request: APInvoiceRequest) -> AgentAnalysis:
        """One bounded run. The agent reads; it never decides and never computes money."""
        client, agent_id = self._euron(request)
        key = idempotency_key("euron", request.customer_id, request.process_id, agent_id)
        task = (
            "Review this supplier invoice for anomalies a finance reviewer should see. "
            "Do not compute totals, tax or amounts: they are validated deterministically. "
            "Return findings and open questions only."
        )
        run: AgentRun = client.start_agent_run(
            agent_id,
            task=task,
            idempotency_key=key,
            input_payload={
                "document_sha256": request.document.sha256,
                "customer_id": request.customer_id,
                "process_id": request.process_id,
            },
            wait_seconds=60,
        )
        output = dict(run.output or {})
        # Numbers an agent returns are discarded: only narrative fields survive validation.
        analysis = AgentAnalysis(
            narrative=str(output.get("narrative", "")),
            findings=tuple(
                {
                    "kind": str(f.get("kind", "note")),
                    "detail": str(f.get("detail", "")),
                    "severity": str(f.get("severity", "info")),
                }
                for f in output.get("findings", [])
                if isinstance(f, Mapping)
            ),
            open_questions=tuple(str(q) for q in output.get("open_questions", [])),
            run_id=run.run_id,
            model=output.get("model"),
        )
        self._evidence_log(request).append(
            "agent_analysis",
            source_system="euron",
            source_ref=run.run_id,
            payload_hash=payload_hash(analysis.model_dump()),
            detail={"findings": len(analysis.findings)},
        )
        return analysis

    @activity.defn
    def validate_rules(self, request: APInvoiceRequest) -> ValidationSummary:
        payload = self.build_payload(request)
        report = validate_supplier_invoice(
            payload, self.validation_context(request), self.policy
        )
        summary = ValidationSummary(
            results=tuple(
                ValidationResult(rule=r.rule, outcome=r.outcome.value, detail=r.detail)
                for r in report.results
            ),
            passed=report.passed,
            warnings=tuple(r.detail for r in report.warnings),
        )
        self._evidence_log(request).append(
            "validation",
            source_system="platform",
            source_ref=request.process_id,
            payload_hash=payload_hash(summary.model_dump()),
            detail={"passed": summary.passed, "failed": list(summary.failed_rules())},
        )
        return summary

    @activity.defn
    def build_payload(self, request: APInvoiceRequest) -> SupplierInvoicePayload:
        binding = self._binding(request)
        return SupplierInvoicePayload(
            customer_id=request.customer_id,
            legal_entity=request.legal_entity,
            company=binding.company,
            site=binding.site,
            supplier_ref=request.supplier_ref,
            supplier_invoice_number=request.supplier_invoice_number,
            invoice_date=request.invoice_date,
            currency=request.currency,
            lines=request.lines,
            net_total=request.net_total,
            tax_total=request.tax_total,
            grand_total=request.grand_total,
            purchase_order_ref=request.purchase_order_ref,
            document_sha256=request.document.sha256,
        )

    @activity.defn
    def request_approval(
        self, request: APInvoiceRequest, payload: SupplierInvoicePayload
    ) -> ApprovalInfo:
        state = self.approvals.request(
            process_id=request.process_id,
            customer_id=request.customer_id,
            site=payload.site,
            legal_entity=payload.legal_entity,
            company=payload.company,
            subject_ref=(
                f"{PURCHASE_INVOICE}:{payload.supplier_ref}:"
                f"{payload.supplier_invoice_number}"
            ),
            payload=approval_subject(payload, process_id=request.process_id),
            requested_by=request.prepared_by,
            required_role=request.required_approver_role,
        )
        self._evidence_log(request).append(
            "approval_requested",
            source_system="platform",
            source_ref=state.request.approval_id,
            payload_hash=state.request.payload_hash,
        )
        return ApprovalInfo(
            approval_id=state.request.approval_id,
            payload_hash=state.request.payload_hash,
            status=state.status.value,
        )

    @activity.defn
    def confirm_approval(
        self,
        request: APInvoiceRequest,
        payload: SupplierInvoicePayload,
        decision: ApprovalSignal,
    ) -> bool:
        """Record the human decision and confirm it still matches this payload."""
        state: ApprovalState | None = self.approvals.store.get(decision.approval_id)
        if state is None:
            raise VerificationError("approval record not found")
        recorded = (
            ApprovalDecision.APPROVED
            if decision.decision is Decision.APPROVED
            else ApprovalDecision.REJECTED
        )
        if state.status is ApprovalStatus.PENDING:
            state = self.approvals.decide(
                state,
                decision=recorded,
                approver_id=decision.approver_id,
                approver_kind=ActorKind.HUMAN_APPROVER,
                payload_hash_seen=decision.payload_hash,
                comment=decision.comment,
                acknowledged_warnings=decision.acknowledged_warnings,
            )
        elif state.record is not None and state.record.decision is not recorded:
            # A conflicting second decision cannot rewrite what was recorded.
            raise VerificationError("approval already carries a different decision")

        self._evidence_log(request).append(
            "approval_recorded",
            source_system="platform",
            source_ref=state.request.approval_id,
            payload_hash=state.request.payload_hash,
            detail={"approver": decision.approver_id, "decision": recorded.value},
        )
        if recorded is ApprovalDecision.REJECTED:
            return False
        self.approvals.verify_for_submission(
            state,
            approval_subject(payload, process_id=request.process_id),
            process_id=request.process_id,
            customer_id=request.customer_id,
            site=payload.site,
            legal_entity=payload.legal_entity,
        )
        return state.status is ApprovalStatus.APPROVED

    @activity.defn
    def create_draft(
        self, request: APInvoiceRequest, payload: SupplierInvoicePayload
    ) -> DraftInfo:
        client = self._erpnext(request)
        document = payload.to_erpnext_document()
        result = client.ensure_draft(
            PURCHASE_INVOICE,
            document,
            match_filters=[
                ["bill_no", "=", payload.supplier_invoice_number],
                ["supplier", "=", payload.supplier_ref],
                ["company", "=", payload.company],
            ],
        )
        name = str(result.document["name"])
        self._evidence_log(request).append(
            "draft_created",
            source_system="erpnext",
            source_ref=name,
            payload_hash=payload_hash(approval_subject(payload, process_id=request.process_id)),
            detail={"created": result.created, "site": payload.site},
        )
        return DraftInfo(
            document_name=name,
            doctype=PURCHASE_INVOICE,
            payload_hash=payload_hash(approval_subject(payload, process_id=request.process_id)),
            created=result.created,
        )

    @activity.defn
    def draft_payload_hash(
        self, request: APInvoiceRequest, payload: SupplierInvoicePayload, document_name: str
    ) -> str:
        """Hash the material fields ERPNext actually stored, in the approved payload's shape."""
        document = self._erpnext(request).get_document(PURCHASE_INVOICE, document_name)
        return payload_hash(erpnext_material_projection(document))

    @activity.defn
    def verify_draft_matches_approval(
        self, request: APInvoiceRequest, payload: SupplierInvoicePayload, document_name: str
    ) -> str:
        """Return 'matches' or the first material difference found on the stored draft."""
        document = self._erpnext(request).get_document(PURCHASE_INVOICE, document_name)
        ok, detail = draft_matches_approval(payload, document)
        self._evidence_log(request).append(
            "draft_compared",
            source_system="erpnext",
            source_ref=document_name,
            payload_hash=payload_hash(document),
            detail={"match": ok, "detail": detail},
        )
        return "matches" if ok else detail

    @activity.defn
    def submit_document(
        self, request: APInvoiceRequest, payload: SupplierInvoicePayload, document_name: str
    ) -> SubmitOutcome:
        """Submit, then establish what actually happened by reading the document back.

        A lost response is not a failure and not a success: the document is the evidence. A draft
        that still matches the approved snapshot may be retried under the same business identity;
        anything else stops for a human.
        """
        client = self._erpnext(request)
        transport_error: str | None = None
        try:
            client.submit_document(PURCHASE_INVOICE, document_name)
        except ExternalServiceError as exc:
            # Any submit failure is resolved by reading the document, not by guessing.
            transport_error = str(exc)

        try:
            document = client.get_document(PURCHASE_INVOICE, document_name)
        except ExternalServiceError as exc:
            outcome = SubmitOutcome(
                status="ambiguous",
                doctype=PURCHASE_INVOICE,
                document_name=document_name,
                docstatus=-1,
                detail=f"submit unconfirmed and read-back failed: {exc}",
            )
            self._record_submit(request, document_name, outcome)
            return outcome

        docstatus = int(document.get("docstatus", 0))
        if docstatus == 1:
            status = "already_submitted" if transport_error else "submitted"
            detail = "response lost; document is submitted" if transport_error else "submitted"
        elif docstatus == 0:
            ok, why = draft_matches_approval(payload, document)
            status = "still_draft" if ok else "ambiguous"
            detail = (
                "submit did not take effect; draft still matches the approved snapshot"
                if ok
                else f"draft no longer matches the approval: {why}"
            )
        elif docstatus == 2:
            status, detail = "cancelled", "document is cancelled"
        else:
            status, detail = "ambiguous", f"unexpected docstatus {docstatus}"

        outcome = SubmitOutcome(
            status=status,
            doctype=PURCHASE_INVOICE,
            document_name=document_name,
            docstatus=docstatus,
            detail=detail,
        )
        self._record_submit(request, document_name, outcome)
        return outcome

    def _record_submit(
        self, request: APInvoiceRequest, document_name: str, outcome: SubmitOutcome
    ) -> None:
        self._evidence_log(request).append(
            "submit_attempted",
            source_system="erpnext",
            source_ref=document_name,
            payload_hash=payload_hash(outcome.model_dump()),
            detail={"status": outcome.status, "docstatus": outcome.docstatus},
        )

    @activity.defn
    def verify_posting(
        self, request: APInvoiceRequest, payload: SupplierInvoicePayload, document_name: str
    ) -> PostingVerification:
        verification = self._erpnext(request).verify_posted(
            PURCHASE_INVOICE, document_name, payload
        )
        self._evidence_log(request).append(
            "posting_verified" if verification.verified else "posting_unverified",
            source_system="erpnext",
            source_ref=document_name,
            payload_hash=payload_hash(verification.model_dump()),
            detail={
                "docstatus": verification.docstatus,
                "gl_entries": verification.gl_entry_count,
            },
        )
        return verification

    @activity.defn
    def record_evidence(
        self, request: APInvoiceRequest, kind: str, detail: str = ""
    ) -> str:
        record = self._evidence_log(request).append(
            kind,
            source_system="platform",
            source_ref=request.process_id,
            payload_hash=payload_hash({"kind": kind, "detail": detail}),
            detail={"detail": detail},
        )
        return record.record_hash

    @activity.defn
    def record_posting_evidence(
        self,
        request: APInvoiceRequest,
        payload: SupplierInvoicePayload,
        verification: PostingVerification,
    ) -> str:
        chain = self._evidence_log(request)
        chain.append(
            "process_completed",
            source_system="platform",
            source_ref=verification.document_name,
            payload_hash=payload_hash(approval_subject(payload, process_id=request.process_id)),
            detail={"verified": verification.verified, "site": payload.site},
        )
        chain.verify()
        return chain.root_hash


__all__ = ["APInvoiceActivities", "DocumentReceipt"]
