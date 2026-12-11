"""WF-02 accounts payable: the typed contract for one supplier invoice.

These models are the boundary between the Temporal workflow, the activities, the deterministic
rules and the ERPNext document. Nothing here computes money from agent output.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict


class ProcessState(str, Enum):
    RECEIVED = "received"
    EXTRACTING = "extracting"
    EXTRACTED = "extracted"
    ANALYSING = "analysing"
    VALIDATED = "validated"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    DRAFTING = "drafting"
    DRAFT_CREATED = "draft_created"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    VERIFIED = "verified"
    VALIDATION_FAILED = "validation_failed"
    APPROVAL_EXPIRED = "approval_expired"
    APPROVAL_INVALIDATED = "approval_invalidated"
    SUBMISSION_AMBIGUOUS = "submission_ambiguous"
    NEEDS_REVIEW = "needs_review"
    DISCREPANCY = "discrepancy"
    FAILED_VERIFICATION = "failed_verification"


def money_str(value: Any) -> str:
    """Fixed two-decimal string, so a payload and its ERPNext read-back hash identically."""
    return format(Decimal(str(value)).quantize(Decimal("0.01")), "f")


def qty_str(value: Any) -> str:
    return format(Decimal(str(value)).quantize(Decimal("0.0001")), "f")


class InvoiceLine(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    description: str
    quantity: Decimal
    unit_price: Decimal
    net_amount: Decimal
    tax_rate: Decimal
    tax_amount: Decimal
    expense_account: str
    cost_center: str | None = None


class SupplierInvoicePayload(BaseModel):
    """The exact business payload a human approves and ERPNext receives."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    customer_id: str
    legal_entity: str
    company: str
    site: str
    supplier_ref: str
    supplier_invoice_number: str
    invoice_date: date
    due_date: date | None = None
    currency: str
    lines: tuple[InvoiceLine, ...]
    net_total: Decimal
    tax_total: Decimal
    grand_total: Decimal
    purchase_order_ref: str | None = None
    tax_account: str | None = None
    document_sha256: str

    def approval_snapshot(self, *, process_id: str) -> dict[str, Any]:
        """The canonical object a human approves.

        It binds identity (customer, process, Site, legal entity, Company), the document, the
        supplier, every monetary value, every accounting-relevant item field, the tax rows and the
        purchase-order reference. Hashing a subset of this would let a material change slip through
        an approval.
        """
        return {
            "schema": "approval-snapshot/v2",
            "process_id": process_id,
            "customer_id": self.customer_id,
            "site": self.site,
            "legal_entity": self.legal_entity,
            "company": self.company,
            "doctype": "Purchase Invoice",
            "supplier_ref": self.supplier_ref,
            "supplier_invoice_number": self.supplier_invoice_number,
            "invoice_date": self.invoice_date.isoformat(),
            "due_date": self.due_date.isoformat() if self.due_date else None,
            "currency": self.currency,
            "net_total": money_str(self.net_total),
            "tax_total": money_str(self.tax_total),
            "grand_total": money_str(self.grand_total),
            "purchase_order_ref": self.purchase_order_ref,
            "document_sha256": self.document_sha256,
            "items": [
                {
                    "description": line.description,
                    "quantity": qty_str(line.quantity),
                    "unit_price": money_str(line.unit_price),
                    "net_amount": money_str(line.net_amount),
                    "tax_rate": qty_str(line.tax_rate),
                    "tax_amount": money_str(line.tax_amount),
                    "expense_account": line.expense_account,
                    "cost_center": line.cost_center,
                }
                for line in self.lines
            ],
            "taxes": [
                {
                    "account_head": self.tax_account,
                    "rate": qty_str(rate),
                }
                for rate in sorted({line.tax_rate for line in self.lines if line.tax_rate > 0})
            ],
        }

    def to_erpnext_document(self) -> dict[str, Any]:
        """The document sent to ERPNext. Its canonical projection is the approval subject."""
        document: dict[str, Any] = {
            "doctype": "Purchase Invoice",
            "company": self.company,
            "supplier": self.supplier_ref,
            "bill_no": self.supplier_invoice_number,
            "bill_date": self.invoice_date.isoformat(),
            "posting_date": self.invoice_date.isoformat(),
            "currency": self.currency,
            "items": [
                {
                    "item_name": line.description,
                    "description": line.description,
                    "qty": qty_str(line.quantity),
                    "rate": money_str(line.unit_price),
                    "amount": money_str(line.net_amount),
                    "expense_account": line.expense_account,
                    **({"cost_center": line.cost_center} if line.cost_center else {}),
                }
                for line in self.lines
            ],
        }
        taxes = [
            {
                "charge_type": "On Net Total",
                "account_head": self.tax_account or "",
                "rate": qty_str(rate),
                "description": f"Tax {qty_str(rate)}%",
            }
            for rate in sorted({line.tax_rate for line in self.lines if line.tax_rate > 0})
        ]
        if taxes:
            document["taxes"] = taxes
        if self.due_date is not None:
            document["due_date"] = self.due_date.isoformat()
        if self.purchase_order_ref:
            document["purchase_order"] = self.purchase_order_ref
        return document


class AgentFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str
    detail: str
    severity: str = "info"


class AgentAnalysis(BaseModel):
    """What a bounded agent is allowed to return. No amounts, no decisions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    narrative: str
    findings: tuple[AgentFinding, ...] = ()
    open_questions: tuple[str, ...] = ()
    run_id: str
    model: str | None = None


class ExtractedDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_sha256: str
    filename: str
    text: str
    page_count: int
    engine: str = "docling"
    engine_version: str = ""
    warnings: tuple[str, ...] = ()


class DocumentReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    customer_id: str
    process_id: str
    object_key: str
    sha256: str
    filename: str
    mime_type: str
    received_at: str


class APInvoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    process_id: str
    correlation_id: str
    customer_id: str
    legal_entity: str
    document: DocumentReceipt
    supplier_ref: str
    supplier_invoice_number: str
    invoice_date: date
    currency: str
    lines: tuple[InvoiceLine, ...]
    net_total: Decimal
    tax_total: Decimal
    grand_total: Decimal
    purchase_order_ref: str | None = None
    prepared_by: str = "client-finance-agent"
    required_approver_role: str | None = None


class Decision(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalSignal(BaseModel):
    """A human decision arriving from the authenticated approval interface.

    ``decision`` is explicit: the workflow must never infer it, and a rejection must never be able
    to travel down the approval path.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str
    approver_id: str
    payload_hash: str
    decision: Decision
    comment: str | None = None
    acknowledged_warnings: tuple[str, ...] = ()


class SubmitOutcome(BaseModel):
    """What a submit attempt actually established, including the ambiguous cases."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str  # submitted | already_submitted | still_draft | ambiguous | cancelled
    doctype: str
    document_name: str
    docstatus: int
    detail: str = ""

    @property
    def posted(self) -> bool:
        return self.status in ("submitted", "already_submitted") and self.docstatus == 1


class ValidationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rule: str
    outcome: str
    detail: str = ""


class ValidationSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    results: tuple[ValidationResult, ...] = ()
    passed: bool = True
    warnings: tuple[str, ...] = ()

    def failed_rules(self) -> tuple[str, ...]:
        return tuple(r.rule for r in self.results if r.outcome == "fail")


class ApprovalInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str
    payload_hash: str
    status: str


class SiteBindingInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    customer_id: str
    site: str
    site_base_url: str
    secret_path: str
    company: str
    company_currency: str


class DraftInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_name: str
    doctype: str
    payload_hash: str
    created: bool


class SubmittedInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_name: str
    doctype: str
    docstatus: int


class PostingVerification(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    verified: bool
    doctype: str
    document_name: str
    docstatus: int
    gl_entry_count: int
    detail: str = ""


class APInvoiceResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    process_id: str
    state: ProcessState
    approval_id: str | None = None
    erpnext_document: str | None = None
    verification: PostingVerification | None = None
    evidence_root: str | None = None
    detail: str = ""

    @property
    def posted(self) -> bool:
        return self.state is ProcessState.VERIFIED


def erpnext_material_projection(document: Mapping[str, Any]) -> dict[str, Any]:
    """The material fields of a Purchase Invoice, in the shape the payload defines.

    Used on both sides of the approval: once when the payload is approved, once on the document
    ERPNext returns for the draft. Equal projections mean the approved payload is what will post.
    """
    items = [
        {
            "item_name": str(row.get("item_name") or row.get("description") or ""),
            "qty": qty_str(row.get("qty", 0)),
            "rate": money_str(row.get("rate", 0)),
            "amount": money_str(row.get("amount", 0)),
            "expense_account": str(row.get("expense_account") or ""),
            "cost_center": str(row.get("cost_center") or ""),
        }
        for row in document.get("items", []) or []
    ]
    taxes = [
        {
            "charge_type": str(row.get("charge_type") or ""),
            "account_head": str(row.get("account_head") or ""),
            "rate": qty_str(row.get("rate", 0)),
            "description": str(row.get("description") or ""),
        }
        for row in document.get("taxes", []) or []
    ]
    projection: dict[str, Any] = {
        "doctype": "Purchase Invoice",
        "company": str(document.get("company") or ""),
        "supplier": str(document.get("supplier") or ""),
        "bill_no": str(document.get("bill_no") or ""),
        "bill_date": str(document.get("bill_date") or "")[:10],
        "posting_date": str(document.get("posting_date") or "")[:10],
        "currency": str(document.get("currency") or ""),
        "items": items,
        "taxes": taxes,
    }
    if document.get("due_date"):
        projection["due_date"] = str(document["due_date"])[:10]
    if document.get("purchase_order"):
        projection["purchase_order"] = str(document["purchase_order"])
    return projection


def approval_subject(payload: "SupplierInvoicePayload", *, process_id: str) -> dict[str, Any]:
    """The exact object a human approves: the canonical snapshot, not a document subset."""
    return payload.approval_snapshot(process_id=process_id)


def draft_matches_approval(
    payload: "SupplierInvoicePayload", draft: Mapping[str, Any]
) -> tuple[bool, str]:
    """Compare an ERPNext draft's stored material fields against the approved snapshot."""
    snapshot = payload.approval_snapshot(process_id="")
    projection = erpnext_material_projection(draft)
    if money_str(draft.get("grand_total", 0)) != snapshot["grand_total"]:
        return False, "grand_total differs"
    if str(draft.get("currency", "")).upper() != snapshot["currency"]:
        return False, "currency differs"
    if str(draft.get("supplier", "")) != snapshot["supplier_ref"]:
        return False, "supplier differs"
    if str(draft.get("company", "")) != snapshot["company"]:
        return False, "company differs"
    if str(draft.get("bill_no", "")) != snapshot["supplier_invoice_number"]:
        return False, "supplier invoice number differs"
    approved_items = [
        (i["item_name"], i["qty"], i["rate"], i["amount"], i["expense_account"], i["cost_center"])
        for i in projection["items"]
    ]
    expected_items = [
        (i["description"], i["quantity"], i["unit_price"], i["net_amount"], i["expense_account"], i["cost_center"] or "")
        for i in snapshot["items"]
    ]
    if approved_items != expected_items:
        return False, "item lines differ"
    return True, "matches"


def payload_of(request: APInvoiceRequest, *, site: str, company: str) -> SupplierInvoicePayload:
    """Build the approvable payload from a request and its resolved Site binding."""
    return SupplierInvoicePayload(
        customer_id=request.customer_id,
        legal_entity=request.legal_entity,
        company=company,
        site=site,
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


def as_mapping(model: BaseModel) -> Mapping[str, Any]:
    return model.model_dump(mode="python")
