"""Activities for WF-02.

Each activity is a thin, typed step: it applies the platform's rules, calls one adapter, and
records evidence. Business decisions (does this pass, may this be submitted) are made from the
returned values, not inside the adapter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Callable, Mapping, Protocol, cast

from temporalio import activity
from temporalio.exceptions import ApplicationError

from finance_platform.domain.approvals import (
    ApprovalCheck,
    ApprovalError,
    ApprovalService,
    ApprovalStatus,
)
from finance_platform.domain.canonical import ApprovalIdentity, build_snapshot, snapshot_hash
from finance_platform.domain.evidence import EvidenceLog
from finance_platform.domain.finance_processes.extraction import (
    ExtractionConflict,
    ExtractionIncomplete,
    NormalizedInvoice,
    normalise_extraction,
)
from finance_platform.domain.finance_processes.ap_invoice import (
    AgentAnalysis,
    AgentFinding,
    APInvoiceRequest,
    ApprovalInfo,
    DecisionReference,
    DocumentReceipt,
    DraftInfo,
    ExtractedDocument,
    InvoiceLine,
    PostingVerification,
    SiteBindingInfo,
    SubmitOutcome,
    SupplierInvoicePayload,
    ValidationResult,
    ValidationSummary,
    approval_subject,
    draft_matches_snapshot,
    financial_projection_of_document,
    first_projection_difference,
    money_str,
    unsupported_material_settings,
)
from finance_platform.domain.ids import idempotency_key, payload_hash
from finance_platform.domain.integration_mappings import ClientRegistry, resolve_site
from finance_platform.domain.policies import (
    ValidationContext,
    ValidationPolicy,
    validate_supplier_invoice,
)
from finance_platform.integrations.base import ExternalServiceError, VerificationError
from finance_platform.integrations.erpnext.client import (
    ErpNextClient,
    GLResultIncomplete,
    PostingUnverifiable,
)
from finance_platform.integrations.euron.client import AgentRun, EuronClient
from finance_platform.logging import get_logger
from finance_platform.security.authorization import CustomerAuthorizer, CustomerContext
from finance_platform.security.context import (
    ROLE_PERMISSIONS,
    ActorContext,
    AuthorizationError,
    build_tool_scope,
)
from finance_platform.security.gateway import GatewayRequest, IntegrationGateway
from finance_platform.security.identity import IdentityError
from finance_platform.security.policy import authorize_operation
from finance_platform.storage import DocumentOwnershipError, ObjectStore, read_document

log = get_logger("finance_platform.activities.ap_invoice")

PURCHASE_INVOICE = "Purchase Invoice"
SUBMIT_OPERATION = "erpnext.submit_document"
READ_OPERATION = "erpnext.read_document"
DRAFT_OPERATION = "erpnext.create_draft"
GL_READ_OPERATION = "erpnext.read_gl"
EVIDENCE_READ_OPERATION = "evidence.read_document"
APPROVAL_REQUEST_OPERATION = "approval.request"
AGENT_RUN_OPERATION = "euron.start_agent_run"


class Extractor(Protocol):
    def convert(self, data: bytes, *, filename: str) -> ExtractedDocument: ...


@dataclass
class APInvoiceActivities:
    """Dependency container plus the activity methods Temporal registers."""

    registry: ClientRegistry
    extractor: Extractor
    euron_factory: Callable[[str], tuple[EuronClient, str]]
    erpnext_factory: Callable[[SiteBindingInfo], ErpNextClient]
    approvals: ApprovalService
    store: ObjectStore
    #: The gateway and the service account's own context. Without both, posting is refused.
    gateway: IntegrationGateway | None = None
    service_account: ActorContext | None = None
    #: Recomputes the service account from the authoritative registry at call time, so a customer
    #: provisioned after the worker started is not invisible and a stale binding is not reused.
    service_account_resolver: Callable[[], ActorContext] | None = None
    service_account_id: str = "finance-platform-service-account"
    validation_context: Callable[[APInvoiceRequest], ValidationContext] = lambda _r: ValidationContext()
    policy: ValidationPolicy = field(default_factory=ValidationPolicy)
    #: Keyed by (customer, process): a process id is not globally unique, so two customers' process
    #: 1 must not share one evidence chain.
    _evidence: dict[tuple[str, str], EvidenceLog] = field(
        default_factory=dict[tuple[str, str], EvidenceLog]
    )

    # -- helpers ---------------------------------------------------------
    def _evidence_log(self, request: APInvoiceRequest) -> EvidenceLog:
        key = (request.customer_id, request.process_id)
        log_ = self._evidence.get(key)
        if log_ is None:
            log_ = EvidenceLog(
                customer_id=request.customer_id,
                process_id=request.process_id,
                correlation_id=request.correlation_id,
            )
            self._evidence[key] = log_
        return log_

    def _binding(self, request: APInvoiceRequest) -> SiteBindingInfo:
        record, entity = resolve_site(self.registry, request.customer_id, request.legal_entity)
        return SiteBindingInfo(
            customer_id=request.customer_id,
            site=record.site.site_name,
            site_base_url=record.site.base_url,
            secret_path=record.site.secret_path,
            legal_entity=entity.code,
            company=entity.name,
            company_currency=entity.currency,
        )

    def _erpnext(
        self, request: APInvoiceRequest, authorizer: CustomerAuthorizer | None = None
    ) -> ErpNextClient:
        """A client for this customer's Site, bound to the authority of this call.

        The factory only knows the binding; the authority comes from the authenticated principal the
        activity resolved, so a client that is reused between calls cannot carry a previous call's
        scope with it.
        """
        binding = self._binding(request)
        from finance_platform.integrations.erpnext.client import ErpNextCompanyBinding

        client = self.erpnext_factory(binding)
        expected = ErpNextCompanyBinding.from_site_binding(binding)
        if client.company_binding != expected:
            raise ApplicationError(
                "the customer ERPNext factory did not preserve the registry-resolved Company binding",
                type="CompanyBindingMismatch",
                non_retryable=True,
            )
        if authorizer is not None:
            client.bind_authorizer(authorizer)
        return client

    # -- authorization ---------------------------------------------------
    def _principal(
        self, assertion: str | None, *, operation: str, request: APInvoiceRequest
    ) -> ActorContext:
        """Resolve the authenticated principal behind an assertion, and authorize one operation.

        A name in the request ("client-finance-agent") is a label, not an identity: it is caller
        authored and any caller can write it. The assertion is verified by the trusted verifier the
        approval service holds, and only its claims may authorize anything. No verifier, no
        assertion, or a refused assertion denies the operation before any external call.
        """
        verifier = getattr(self.approvals, "identity", None)
        if verifier is None:
            raise ApplicationError(
                "no identity verifier is configured, so no principal can be authenticated and the "
                "operation is refused",
                type="IdentityUnavailable",
                non_retryable=True,
            )
        if not assertion:
            raise ApplicationError(
                f"{operation} requires an authenticated principal; the request carries no "
                "authentication assertion",
                type="IdentityUnavailable",
                non_retryable=True,
            )
        try:
            claims = verifier.verify(assertion)
        except IdentityError as exc:
            raise ApplicationError(
                f"the principal behind this request could not be authenticated: {exc}",
                type=type(exc).__name__,
                non_retryable=True,
            ) from exc
        granted = frozenset(claims.permissions) - ROLE_PERMISSIONS[claims.kind]
        try:
            actor = ActorContext(
                actor_id=claims.principal_id,
                kind=claims.kind,
                customer_ids=frozenset(claims.customer_ids),
                legal_entities=frozenset(claims.legal_entities),
                granted=granted,
            )
            authorize_operation(
                actor,
                operation,
                customer_id=request.customer_id,
                legal_entity=request.legal_entity,
            )
        except AuthorizationError as exc:
            raise ApplicationError(
                f"the authenticated principal may not {operation} for customer "
                f"{request.customer_id}: {exc}",
                type=type(exc).__name__,
                non_retryable=True,
            ) from exc
        return actor

    def _customer_authorizer(
        self, request: APInvoiceRequest, actor: ActorContext, operations: tuple[str, ...]
    ) -> CustomerAuthorizer:
        """Mint this process's scope for that principal and hand back the authorizing boundary.

        The scope narrows the principal's authority to one customer, one Site and one process; the
        gateway then re-checks the actor, the customer, the Site, the legal entity, the operation and
        the credential reference on every call.
        """
        if self.gateway is None:
            raise ApplicationError(
                "no integration gateway is configured, so no customer Site operation is authorized",
                type="ScopeViolation",
                non_retryable=True,
            )
        binding = self._binding(request)
        run_id = self._process_run_id(request, actor)
        try:
            scope = build_tool_scope(
                actor,
                run_id=run_id,
                customer_id=request.customer_id,
                site=binding.site,
                operations=operations,
            )
        except AuthorizationError as exc:
            raise ApplicationError(
                f"no scope can be minted for this principal: {exc}",
                type=type(exc).__name__,
                non_retryable=True,
            ) from exc
        self.gateway.register_scope(scope)
        return CustomerAuthorizer(
            CustomerContext(
                gateway=self.gateway,
                actor=actor,
                customer_id=request.customer_id,
                site=binding.site,
                legal_entity=request.legal_entity,
                credential_ref=binding.secret_path,
                run_id=run_id,
                site_base_url=binding.site_base_url,
            )
        )

    def _process_run_id(self, request: APInvoiceRequest, actor: ActorContext) -> str:
        return idempotency_key(
            "process-scope", request.customer_id, request.process_id, actor.actor_id
        )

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
        self._principal(
            request.prepared_by_assertion,
            operation=EVIDENCE_READ_OPERATION,
            request=request,
        )
        try:
            data = read_document(
                self.store,
                customer_id=request.customer_id,
                object_key=request.document.object_key,
                expected_sha256=request.document.sha256,
            )
        except DocumentOwnershipError as exc:
            # The read is refused before any byte is returned: this is not a document this customer
            # may see, or not the document that was received.
            raise ApplicationError(
                f"the document could not be read for this customer: {exc}",
                type="DocumentOwnershipRefused",
                non_retryable=True,
            ) from exc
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
            # A purchase order the request claims is a claim like any other: the document has to
            # establish it, or a human has to correct it.
            "purchase_order_ref": request.purchase_order_ref or "",
        }
        try:
            normalised = normalise_extraction(
                extraction,
                declared=declared,
                expected_sha256=request.document.sha256,
                process_id=request.process_id,
                customer_id=request.customer_id,
            )
        except (ExtractionIncomplete, ExtractionConflict) as exc:
            self._evidence_log(request).append(
                "extraction_incomplete",
                source_system=extraction.engine,
                source_ref=extraction.source_sha256,
                payload_hash=payload_hash({"error": str(exc)}),
                detail={"detail": str(exc)},
            )
            raise ApplicationError(
                str(exc), type=type(exc).__name__, non_retryable=True
            ) from exc
        self._evidence_log(request).append(
            "extraction_normalised",
            source_system=extraction.engine,
            source_ref=extraction.source_sha256,
            payload_hash=payload_hash(
                {
                    "fields": [f.field for f in normalised.fields],
                    "lines": len(normalised.lines),
                    "grand_total": str(normalised.grand_total),
                }
            ),
            detail={
                "engine_version": extraction.engine_version,
                "fields": len(normalised.fields),
                "lines": len(normalised.lines),
                "origins": normalised.origins(),
            },
        )
        return normalised

    @activity.defn
    def analyse_with_agent(self, request: APInvoiceRequest) -> AgentAnalysis:
        """One bounded run. The agent reads; it never decides and never computes money."""
        actor = self._principal(
            request.prepared_by_assertion, operation=AGENT_RUN_OPERATION, request=request
        )
        self._customer_authorizer(
            request, actor, (READ_OPERATION, AGENT_RUN_OPERATION)
        ).authorize(AGENT_RUN_OPERATION)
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
        output: dict[str, Any] = dict(run.output or {})
        # Numbers an agent returns are discarded: only narrative fields survive validation.
        analysis = AgentAnalysis(
            narrative=str(output.get("narrative", "")),
            findings=tuple(
                AgentFinding(
                    kind=str(f.get("kind", "note")),
                    detail=str(f.get("detail", "")),
                    severity=str(f.get("severity", "info")),
                )
                for f in (
                    cast("Mapping[str, Any]", raw)
                    for raw in cast("list[object]", output.get("findings") or [])
                    if isinstance(raw, Mapping)
                )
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
    def validate_rules(
        self, request: APInvoiceRequest, normalized: NormalizedInvoice
    ) -> ValidationSummary:
        payload = self.build_payload(request, normalized)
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
    def build_payload(
        self, request: APInvoiceRequest, normalized: NormalizedInvoice
    ) -> SupplierInvoicePayload:
        """Build the approvable payload from the normalized record and trusted configuration.

        The normalized record is the only source of financial values. There is no fallback to the
        request: a request is a claim that was already compared against the document, and using it
        again here would silently revert to a value the document did not establish.
        """
        self._require_normalized(request, normalized)
        binding = self._binding(request)
        entity = resolve_site(self.registry, request.customer_id, request.legal_entity)[1]

        missing = [
            name
            for name in (
                "supplier_ref",
                "supplier_invoice_number",
                "invoice_date",
                "currency",
            )
            if not getattr(normalized, name)
        ]
        if not normalized.lines:
            missing.append("lines")
        if missing:
            raise ApplicationError(
                "the normalized document does not establish " + ", ".join(missing),
                type="ExtractionIncomplete",
                non_retryable=True,
            )
        if not entity.payable_account:
            raise ApplicationError(
                f"legal entity {entity.code} has no payable control account configured, so the "
                "creditor posting is not part of any approval",
                type="UnrepresentableDocument",
                non_retryable=True,
            )
        if not entity.default_expense_account:
            raise ApplicationError(
                f"legal entity {entity.code} has no default expense account configured, so the "
                "expense side of the invoice cannot be allocated without guessing",
                type="UnrepresentableDocument",
                non_retryable=True,
            )

        lines = tuple(
            InvoiceLine(
                description=line.description,
                quantity=line.quantity,
                unit_price=line.unit_price,
                net_amount=line.net_amount,
                tax_rate=line.tax_rate,
                tax_amount=line.tax_amount,
                expense_account=entity.default_expense_account,
                cost_center=entity.default_cost_center or None,
                project=entity.default_project or None,
            )
            for line in normalized.lines
        )
        self._require_representable(normalized, lines)
        payload = SupplierInvoicePayload(
            customer_id=request.customer_id,
            legal_entity=request.legal_entity,
            company=binding.company,
            site=binding.site,
            supplier_ref=normalized.supplier_ref,
            supplier_invoice_number=normalized.supplier_invoice_number,
            invoice_date=date.fromisoformat(normalized.invoice_date),
            due_date=date.fromisoformat(normalized.due_date) if normalized.due_date else None,
            currency=normalized.currency,
            lines=lines,
            net_total=normalized.net_total,
            tax_total=normalized.tax_total,
            grand_total=normalized.grand_total,
            purchase_order_ref=normalized.purchase_order_ref or None,
            document_sha256=request.document.sha256,
            payable_account=entity.payable_account or None,
            tax_account=entity.default_tax_account or None,
        )
        self._evidence_log(request).append(
            "payload_built",
            source_system="platform",
            source_ref=request.process_id,
            payload_hash=payload_hash(approval_subject(payload, process_id=request.process_id)),
            detail={
                "origins": self._payload_origins(normalized, entity),
                "lines": len(lines),
            },
        )
        return payload

    @staticmethod
    def _payload_origins(normalized: NormalizedInvoice, entity: Any) -> dict[str, str]:
        """Where every field in the payload came from: the document, configuration, or a human."""
        origins = normalized.origins()
        origins.update(
            {
                "company": f"config:entity/{entity.code}.name",
                "site": "config:site-binding",
                "payable_account": f"config:entity/{entity.code}.payable_account",
                "tax_account": f"config:entity/{entity.code}.default_tax_account",
                "lines[].expense_account": f"config:entity/{entity.code}.default_expense_account",
                "lines[].cost_center": f"config:entity/{entity.code}.default_cost_center",
            }
        )
        return origins

    @staticmethod
    def _require_representable(
        normalized: NormalizedInvoice, lines: tuple[InvoiceLine, ...]
    ) -> None:
        """The canonical projection expresses money at two decimals.

        An amount the projection cannot express would be rounded on its way into the approved
        snapshot, so the approval would cover a number the document never stated. That is refused
        here rather than rounded: a transaction currency with more than two decimals is outside the
        supported contract until the projection carries a per-currency precision.
        """
        quantum = Decimal("0.01")
        values = {
            "net_total": normalized.net_total,
            "tax_total": normalized.tax_total,
            "grand_total": normalized.grand_total,
        }
        for index, line in enumerate(lines):
            values[f"lines[{index}].unit_price"] = line.unit_price
            values[f"lines[{index}].net_amount"] = line.net_amount
            values[f"lines[{index}].tax_amount"] = line.tax_amount
        finer = [name for name, value in values.items() if value != value.quantize(quantum)]
        if finer:
            raise ApplicationError(
                "the approved payload cannot express "
                + ", ".join(finer)
                + " at the projection's two decimals, so it is refused rather than rounded",
                type="UnrepresentableDocument",
                non_retryable=True,
            )

    @staticmethod
    def _require_normalized(
        request: APInvoiceRequest, normalized: NormalizedInvoice | None
    ) -> None:
        """The record must be the one this request's document produced.

        An activity can be reached another way, so the binding is checked at the boundary rather
        than trusted from the workflow's order of calls.
        """
        if normalized is None:
            raise ApplicationError(
                "no normalized document was supplied; the payload cannot fall back to the request",
                type="NormalizedDocumentMissing",
                non_retryable=True,
            )
        if not isinstance(cast("object", normalized), NormalizedInvoice):
            raise ApplicationError(
                "the normalized document is not the expected record",
                type="NormalizedDocumentMissing",
                non_retryable=True,
            )
        if normalized.process_id != request.process_id:
            raise ApplicationError(
                "the normalized document belongs to a different process",
                type="NormalizedDocumentMismatch",
                non_retryable=True,
            )
        if normalized.source_sha256 != request.document.sha256:
            raise ApplicationError(
                "the normalized document belongs to a different source document",
                type="NormalizedDocumentMismatch",
                non_retryable=True,
            )

    def _identity(
        self, request: APInvoiceRequest, *, workflow_id: str, document_ref: str = ""
    ) -> ApprovalIdentity:
        """Tenant and process identity resolved from the request and the customer's own binding."""
        binding = self._binding(request)
        return ApprovalIdentity(
            customer_id=request.customer_id,
            site=binding.site,
            legal_entity=request.legal_entity,
            company=binding.company,
            process_id=request.process_id,
            workflow_id=workflow_id,
            doctype=PURCHASE_INVOICE,
            subject_ref=f"{request.supplier_ref}:{request.supplier_invoice_number}",
            document_ref=document_ref,
        )

    @activity.defn
    def request_approval(
        self, request: APInvoiceRequest, payload: SupplierInvoicePayload, workflow_id: str
    ) -> ApprovalInfo:
        """Create the authorization envelope: one workflow, one process, one immutable payload.

        The preparer is the authenticated principal behind the request's assertion, not the label the
        request carries. The label is recorded in evidence so a human can see who the workflow says
        prepared the work, but it grants nothing.
        """
        actor = self._principal(
            request.prepared_by_assertion,
            operation=APPROVAL_REQUEST_OPERATION,
            request=request,
        )
        state = self.approvals.request(
            identity=self._identity(request, workflow_id=workflow_id),
            financial=payload.financial_projection(),
            requested_by=actor.actor_id,
            amount=payload.grand_total,
            required_role=request.required_approver_role,
        )
        self._evidence_log(request).append(
            "approval_requested",
            source_system="platform",
            source_ref=state.approval_id,
            payload_hash=state.request.payload_hash,
            detail={
                "workflow_id": workflow_id,
                "expires_at": state.request.expires_at.isoformat(),
                "canonical_version": state.request.canonical_version,
                "prepared_by_principal": actor.actor_id,
                "prepared_by_label": request.prepared_by,
            },
        )
        return ApprovalInfo(
            approval_id=state.approval_id,
            payload_hash=state.request.payload_hash,
            status=state.status.value,
            expires_at=state.request.expires_at.isoformat(),
        )

    @activity.defn
    def load_approval(
        self, request: APInvoiceRequest, reference: DecisionReference, workflow_id: str
    ) -> ApprovalCheck:
        """Read the decision from the authoritative store and verify it belongs to this workflow.

        The signal is only a pointer. Everything that matters is re-read here: the approval must
        exist, belong to this customer, Site, legal entity, Company, process and workflow, and the
        recorded decision must be the one the pointer names.
        """
        state = self.approvals.get(reference.approval_id)
        if state is None:
            return ApprovalCheck(
                approval_id=reference.approval_id,
                status="invalid",
                decision=None,
                payload_hash="",
                detail="no such approval in the authoritative store",
            )
        mismatched = state.request.identity.differs_from(
            self._identity(request, workflow_id=workflow_id)
        )
        if mismatched:
            return ApprovalCheck(
                approval_id=reference.approval_id,
                status="invalid",
                decision=None,
                payload_hash=state.request.payload_hash,
                detail="the approval belongs to a different " + ", ".join(mismatched),
            )
        record = state.record
        if record is None:
            return ApprovalCheck(
                approval_id=reference.approval_id,
                status=state.status.value,
                decision=None,
                payload_hash=state.request.payload_hash,
                detail="no decision has been recorded for this approval",
            )
        if record.decision_ref != reference.decision_ref:
            return ApprovalCheck(
                approval_id=reference.approval_id,
                status="invalid",
                decision=record.decision.value,
                payload_hash=state.request.payload_hash,
                detail="the signal does not match the recorded decision",
            )
        if record.decision.value != reference.decision.value:
            return ApprovalCheck(
                approval_id=reference.approval_id,
                status="invalid",
                decision=record.decision.value,
                payload_hash=state.request.payload_hash,
                detail="the signal names a different decision than the one recorded",
            )
        self._evidence_log(request).append(
            "approval_loaded",
            source_system="platform",
            source_ref=state.approval_id,
            payload_hash=state.request.payload_hash,
            detail={"status": state.status.value, "decision": record.decision.value},
        )
        return ApprovalCheck(
            approval_id=reference.approval_id,
            status=state.status.value,
            decision=record.decision.value,
            payload_hash=state.request.payload_hash,
            detail=state.detail,
        )

    @activity.defn
    def create_draft(
        self, request: APInvoiceRequest, payload: SupplierInvoicePayload
    ) -> DraftInfo:
        actor = self._principal(
            request.prepared_by_assertion, operation=DRAFT_OPERATION, request=request
        )
        client = self._erpnext(
            request,
            self._customer_authorizer(request, actor, (READ_OPERATION, DRAFT_OPERATION)),
        )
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
    def verify_draft_matches_approval(
        self, request: APInvoiceRequest, approval_id: str, document_name: str, workflow_id: str
    ) -> str:
        """Compare the stored draft against the approved canonical snapshot, in both directions."""
        state = self.approvals.get(approval_id)
        if state is None:
            raise VerificationError("approval record not found")
        mismatched = state.request.identity.differs_from(
            self._identity(request, workflow_id=workflow_id)
        )
        if mismatched:
            return "the approval belongs to a different " + ", ".join(mismatched)
        actor = self._principal(
            request.prepared_by_assertion, operation=READ_OPERATION, request=request
        )
        client = self._erpnext(
            request, self._customer_authorizer(request, actor, (READ_OPERATION,))
        )
        document = client.get_document(PURCHASE_INVOICE, document_name)
        unsupported = unsupported_material_settings(document)
        if unsupported:
            return (
                "the document carries an accounting setting the platform cannot verify: "
                + unsupported[0]
            )
        actual = financial_projection_of_document(document)
        if snapshot_hash(build_snapshot(state.request.identity, actual)) != state.request.payload_hash:
            return first_projection_difference(
                state.request.snapshot.get("financial", {}), actual
            ) or "the document does not reproduce the approved snapshot"
        self._evidence_log(request).append(
            "draft_compared",
            source_system="erpnext",
            source_ref=document_name,
            payload_hash=payload_hash(actual),
            detail={"match": True},
        )
        return "matches"

    @activity.defn
    def submit_document(
        self, request: APInvoiceRequest, approval_id: str, document_name: str, workflow_id: str
    ) -> SubmitOutcome:
        """Authorize and submit. The approval is revalidated here, not trusted from the workflow.

        A correct workflow order is no protection if this activity can be reached another way, so the
        checks live at the boundary: ownership, tenant, process, document identity, canonical payload,
        lifecycle state, authenticated human decision, consumption and the service account's scope.
        """
        state = self.approvals.get(approval_id)
        if state is None:
            raise VerificationError("approval record not found")
        identity = self._identity(request, workflow_id=workflow_id)
        operation_id = idempotency_key(
            "posting",
            request.customer_id,
            request.process_id,
            approval_id,
            PURCHASE_INVOICE,
            document_name,
            state.request.payload_hash,
        )
        authorizer = self._authorize_posting(request)
        client = self._erpnext(request, authorizer)
        document = client.get_document(PURCHASE_INVOICE, document_name)

        unsupported = unsupported_material_settings(document)
        if unsupported:
            raise ApplicationError(
                "refusing to submit a document the platform cannot verify: " + unsupported[0],
                type="UnrepresentableDocument",
                non_retryable=True,
            )
        try:
            self.approvals.check_for_submission(
                approval_id,
                identity=identity,
                financial=financial_projection_of_document(document),
                operation_id=operation_id,
            )
            self.approvals.claim_posting(
                approval_id,
                operation_id=operation_id,
                document_ref=document_name,
                service_account_id=self.service_account_id,
            )
        except ApprovalError as exc:
            self._evidence_log(request).append(
                "submission_refused",
                source_system="platform",
                source_ref=approval_id,
                payload_hash=state.request.payload_hash,
                detail={"reason": type(exc).__name__, "detail": str(exc)},
            )
            raise ApplicationError(
                str(exc), type=type(exc).__name__, non_retryable=True
            ) from exc

        # Only a draft may be submitted. A document that is already submitted was not posted by this
        # operation, so it is a discrepancy: this platform cannot attribute that posting to itself.
        pre_docstatus = int(document.get("docstatus", 0))
        if pre_docstatus != 0:
            classification = (
                "previously_submitted"
                if pre_docstatus == 1
                else "cancelled"
                if pre_docstatus == 2
                else "unexpected"
            )
            outcome = SubmitOutcome(
                status=classification,
                doctype=PURCHASE_INVOICE,
                document_name=document_name,
                docstatus=pre_docstatus,
                detail=(
                    "the document was not a draft before this operation was authorized; the "
                    "platform cannot attribute the posting to itself"
                ),
            )
            self._finalize(request, approval_id, operation_id, ApprovalStatus.FAILED, outcome)
            self._record_submit(
                request, approval_id, operation_id, document_name, outcome, document, True
            )
            return outcome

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
            self._finalize(
                request, approval_id, operation_id, ApprovalStatus.OUTCOME_UNKNOWN, outcome
            )
            self._record_submit(
                request, approval_id, operation_id, document_name, outcome, {}, False
            )
            return outcome

        docstatus = int(document.get("docstatus", 0))
        if docstatus == 1:
            status = "already_submitted" if transport_error else "submitted"
            detail = "response lost; document is submitted" if transport_error else "submitted"
        elif docstatus == 0:
            ok, why = draft_matches_snapshot(
                state.request.snapshot.get("financial", {}),
                document,
                identity=identity,
                payload_hash=state.request.payload_hash,
            )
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
        if status in ("submitted", "already_submitted"):
            self._finalize(request, approval_id, operation_id, ApprovalStatus.POSTED, outcome)
        elif status == "cancelled":
            self._finalize(request, approval_id, operation_id, ApprovalStatus.FAILED, outcome)
        elif status == "ambiguous":
            self._finalize(
                request, approval_id, operation_id, ApprovalStatus.OUTCOME_UNKNOWN, outcome
            )
        # still_draft: the claim stays with this operation, so the controlled retry is the same
        # business attempt and cannot authorize a different document.
        self._record_submit(
            request, approval_id, operation_id, document_name, outcome, document, True
        )
        return outcome

    def _service_account_actor(self) -> ActorContext | None:
        """The service account as of now: a fixed actor, or the registry's current answer."""
        if self.service_account is not None:
            return self.service_account
        if self.service_account_resolver is None:
            return None
        try:
            return self.service_account_resolver()
        except Exception:  # noqa: BLE001 - a resolver that cannot answer denies the operation
            return None

    def _authorize_posting(self, request: APInvoiceRequest) -> CustomerAuthorizer:
        """The executing service account must hold the submit operation for this exact Site.

        The scope is minted by the worker's composition, not by this activity: an activity that
        could mint its own posting authority would make the check a formality.
        """
        actor = self._service_account_actor()
        if self.gateway is None or actor is None:
            raise ApplicationError(
                "no integration gateway or service account is configured; posting is refused",
                type="ScopeViolation",
                non_retryable=True,
            )
        binding = self._binding(request)
        try:
            self.gateway.authorize(
                GatewayRequest(
                    actor=actor,
                    customer_id=request.customer_id,
                    legal_entity=request.legal_entity,
                    site=binding.site,
                    run_id=self._posting_run_id(request),
                    operation=SUBMIT_OPERATION,
                    credential_ref=binding.secret_path,
                )
            )
        except AuthorizationError as exc:
            raise ApplicationError(
                f"the service account may not submit here: {exc}",
                type="ScopeViolation",
                non_retryable=True,
            ) from exc
        return CustomerAuthorizer(
            CustomerContext(
                gateway=self.gateway,
                actor=actor,
                site_base_url=binding.site_base_url,
                customer_id=request.customer_id,
                site=binding.site,
                legal_entity=request.legal_entity,
                credential_ref=binding.secret_path,
                run_id=self._posting_run_id(request),
            )
        )

    def _posting_run_id(self, request: APInvoiceRequest) -> str:
        return idempotency_key("posting-scope", request.customer_id, request.process_id)

    def _finalize(
        self,
        request: APInvoiceRequest,
        approval_id: str,
        operation_id: str,
        status: ApprovalStatus,
        outcome: SubmitOutcome,
    ) -> None:
        try:
            self.approvals.finalize(
                approval_id,
                operation_id=operation_id,
                status=status,
                detail=f"{outcome.status}: {outcome.detail}",
            )
        except ApprovalError as exc:
            # Never swallow this: the posting may exist in ERPNext while the approval lifecycle does
            # not reflect it, so the workflow must not be able to report a verified success.
            raise ApplicationError(
                f"the approval lifecycle could not be finalized after a {outcome.status} "
                f"submit: {exc}",
                type="ApprovalFinalizationFailed",
                non_retryable=False,
            ) from exc

    def _record_submit(
        self,
        request: APInvoiceRequest,
        approval_id: str,
        operation_id: str,
        document_name: str,
        outcome: SubmitOutcome,
        document: Mapping[str, Any],
        read_back_available: bool,
    ) -> None:
        """Evidence for the attempt: which authorization, which operation, what the read-back said.

        When the read-back failed, no document data is recorded: a pre-submit value must never be
        labelled as a post-submit fact.
        """
        state = self.approvals.get(approval_id)
        self._evidence_log(request).append(
            "submit_attempted",
            source_system="erpnext",
            source_ref=document_name,
            payload_hash=payload_hash(outcome.model_dump()),
            detail={
                "approval_id": approval_id,
                "canonical_version": state.request.canonical_version if state else "",
                "approved_payload_hash": state.request.payload_hash if state else "",
                "operation_id": operation_id,
                "service_account": self.service_account_id,
                "status": outcome.status,
                "docstatus": outcome.docstatus,
                "read_back_available": read_back_available,
                "read_back_grand_total": (
                    money_str(document.get("grand_total", 0))
                    if read_back_available and document
                    else ""
                ),
                "detail": outcome.detail,
            },
        )

    @activity.defn
    def verify_posting(
        self,
        request: APInvoiceRequest,
        payload: SupplierInvoicePayload,
        document_name: str,
        approval_id: str = "",
    ) -> PostingVerification:
        """Verify the accounting effect against the approved snapshot, not just the docstatus.

        The client owns the one verification path: it compares the document against the approved
        content and the GL entries against the postings that content implies, with the Company's
        resolved precision and the exact voucher number, voucher type and Company. This activity
        resolves the precision and records the evidence; it does not keep a second, weaker check.
        """
        from finance_platform.domain.precision import PrecisionUnavailable
        from finance_platform.integrations.base import ExternalServiceError

        reviewer = self._principal(
            request.reviewed_by_assertion, operation=GL_READ_OPERATION, request=request
        )
        client = self._erpnext(
            request,
            self._customer_authorizer(
                request, reviewer, (READ_OPERATION, GL_READ_OPERATION)
            ),
        )
        document = client.get_document(PURCHASE_INVOICE, document_name)
        docstatus = int(document.get("docstatus", 0))
        if docstatus != 1:
            return PostingVerification(
                verified=False,
                doctype=PURCHASE_INVOICE,
                document_name=document_name,
                docstatus=docstatus,
                gl_entry_count=0,
                detail="document is not submitted",
            )
        state = self.approvals.get(approval_id) if approval_id else None
        if state is None:
            raise VerificationError(
                "no approval record for this posting, so its accounting effect cannot be verified"
            )
        financial = state.request.snapshot.get("financial", {})
        company = str(financial.get("header", {}).get("company", ""))
        currency = str(financial.get("header", {}).get("currency", ""))
        # The Company's own default currency, from the entity binding: GL amounts are posted in the
        # Company currency, not in the invoice's transaction currency.
        company_currency = self._binding(request).company_currency
        # Precision is resolved from the Site that stores the amounts, and a Site whose precision
        # cannot be established is a Site whose postings cannot be verified.
        try:
            precision = client.currency_precision(
                company=company, currency=company_currency
            )
        except (PrecisionUnavailable, ExternalServiceError) as exc:
            return self._unverifiable(
                request,
                document_name,
                docstatus,
                f"the Company's accounting precision could not be resolved: {exc}",
                approval_id,
            )
        try:
            verification = client.verify_posted(
                PURCHASE_INVOICE,
                document_name,
                financial=financial,
                precision=precision,
                company=company,
                voucher_type=PURCHASE_INVOICE,
            )
        except (GLResultIncomplete, PostingUnverifiable) as exc:
            return self._unverifiable(
                request,
                document_name,
                docstatus,
                f"the posting could not be verified against its expected accounting effect: {exc}",
                approval_id,
            )
        self._evidence_log(request).append(
            "posting_verified" if verification.verified else "posting_unverified",
            source_system="erpnext",
            source_ref=document_name,
            payload_hash=payload_hash(verification.model_dump()),
            detail={
                "docstatus": verification.docstatus,
                "gl_entries": verification.gl_entry_count,
                "approval_id": approval_id,
                "precision": precision.as_evidence(),
                "tolerance": format(precision.minor_unit, "f"),
                "company": company,
                "voucher_type": PURCHASE_INVOICE,
                "invoice_currency": currency,
                "reasons": list(verification.reasons)[:5],
            },
        )
        return verification

    def _unverifiable(
        self,
        request: APInvoiceRequest,
        document_name: str,
        docstatus: int,
        reason: str,
        approval_id: str,
    ) -> PostingVerification:
        """A posting the platform cannot check is not a verified posting."""
        verification = PostingVerification(
            verified=False,
            doctype=PURCHASE_INVOICE,
            document_name=document_name,
            docstatus=docstatus,
            gl_entry_count=0,
            detail=reason,
        )
        self._evidence_log(request).append(
            "posting_unverified",
            source_system="erpnext",
            source_ref=document_name,
            payload_hash=payload_hash(verification.model_dump()),
            detail={"approval_id": approval_id, "reasons": [reason]},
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
        approval_id: str = "",
    ) -> str:
        chain = self._evidence_log(request)
        state = self.approvals.get(approval_id) if approval_id else None
        chain.append(
            "process_completed",
            source_system="platform",
            source_ref=verification.document_name,
            payload_hash=payload_hash(approval_subject(payload, process_id=request.process_id)),
            detail={
                "verified": verification.verified,
                "site": payload.site,
                "approval_id": approval_id,
                "approved_payload_hash": state.request.payload_hash if state else "",
                "approval_status": state.status.value if state else "",
                "approver": state.record.approver_id if state and state.record else "",
                "operation_id": state.claim.operation_id if state and state.claim else "",
                "docstatus": verification.docstatus,
                "gl_entries": verification.gl_entry_count,
                "detail": verification.detail,
            },
        )
        chain.verify()
        return chain.root_hash


__all__ = ["APInvoiceActivities", "DocumentReceipt"]
