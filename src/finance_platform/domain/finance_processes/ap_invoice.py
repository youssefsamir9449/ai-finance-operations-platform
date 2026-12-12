"""WF-02 accounts payable: the typed contract for one supplier invoice.

These models are the boundary between the Temporal workflow, the activities, the deterministic
rules and the ERPNext document. Nothing here computes money from agent output.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any, Collection, Mapping, Sequence, cast

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from finance_platform.domain.canonical import (
    ApprovalIdentity,
    build_snapshot,
    snapshot_hash,
)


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
    item_code: str | None = None
    uom: str | None = None
    project: str | None = None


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
    #: Posting date, when it must differ from the invoice date. Defaults to the invoice date.
    posting_date: date | None = None
    #: Exchange rate into the Company currency. Explicit, never inferred at posting time.
    conversion_rate: Decimal | None = None
    #: The payable account in that Company. Part of the accounting meaning, so part of the approval.
    payable_account: str | None = None
    project: str | None = None

    # -- canonical identity and financial content -------------------------
    def identity(
        self, *, process_id: str, workflow_id: str, document_ref: str = ""
    ) -> ApprovalIdentity:
        """Tenant and process identity for this payload. Never taken from a signal."""
        return ApprovalIdentity(
            customer_id=self.customer_id,
            site=self.site,
            legal_entity=self.legal_entity,
            company=self.company,
            process_id=process_id,
            workflow_id=workflow_id,
            doctype="Purchase Invoice",
            subject_ref=f"{self.supplier_ref}:{self.supplier_invoice_number}",
            document_ref=document_ref,
        )

    def financial_projection(self) -> dict[str, Any]:
        """The accounting content of this payload, in the shape the read-back is compared in.

        Every field here is one that changes what posts to the ledger. Fields the payload does not
        express (returns, withholding, discounts, deferred expense, fixed assets, warehouses,
        templates) are refused by ``unsupported_material_settings`` rather than silently dropped.
        """
        return {
            "doctype": "Purchase Invoice",
            "header": {
                "company": _text(self.company),
                "supplier": _text(self.supplier_ref),
                "bill_no": _text(self.supplier_invoice_number),
                "bill_date": _date_text(self.invoice_date),
                "posting_date": _date_text(self.posting_date or self.invoice_date),
                "due_date": _date_text(self.due_date),
                "currency": _text(self.currency).upper(),
                "conversion_rate": _rate_text(self.conversion_rate),
                "credit_to": _text(self.payable_account),
                "purchase_order": _text(self.purchase_order_ref),
                "project": _text(self.project),
                "is_return": "0",
                "update_stock": "0",
                "apply_tds": "0",
            },
            "items": [
                {
                    "item_code": _text(line.item_code),
                    "item_name": _text(line.description),
                    "description": _text(line.description),
                    "qty": qty_str(line.quantity),
                    "uom": _text(line.uom),
                    "stock_uom": _text(line.uom),
                    "rate": money_str(line.unit_price),
                    "amount": money_str(line.net_amount),
                    "net_rate": money_str(line.unit_price),
                    "net_amount": money_str(line.net_amount),
                    "expense_account": _text(line.expense_account),
                    "cost_center": _text(line.cost_center),
                    "project": _text(line.project),
                }
                for line in self.lines
            ],
            "taxes": self._tax_rows(),
            "totals": {
                "net_total": money_str(self.net_total),
                "tax_total": money_str(self.tax_total),
                "grand_total": money_str(self.grand_total),
            },
        }

    def _tax_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for rate in sorted({line.tax_rate for line in self.lines if line.tax_rate > 0}):
            amount = sum(
                (line.tax_amount for line in self.lines if line.tax_rate == rate), Decimal("0")
            )
            rows.append(
                {
                    "charge_type": "On Net Total",
                    "account_head": _text(self.tax_account),
                    "cost_center": "",
                    "rate": qty_str(rate),
                    "tax_amount": money_str(amount),
                    "category": "Total",
                    "add_deduct_tax": "Add",
                    "description": f"Tax {qty_str(rate)}%",
                }
            )
        return rows

    def to_erpnext_document(self) -> dict[str, Any]:
        """The document sent to ERPNext. Its projection is what the approval covers."""
        header = self.financial_projection()["header"]
        document: dict[str, Any] = {
            "doctype": "Purchase Invoice",
            "company": header["company"],
            "supplier": header["supplier"],
            "bill_no": header["bill_no"],
            "bill_date": header["bill_date"],
            "posting_date": header["posting_date"],
            "currency": header["currency"],
            "conversion_rate": header["conversion_rate"],
            "items": [
                {
                    "item_name": row["item_name"],
                    "description": row["description"],
                    "qty": row["qty"],
                    "rate": row["rate"],
                    "amount": row["amount"],
                    "net_rate": row["net_rate"],
                    "net_amount": row["net_amount"],
                    "expense_account": row["expense_account"],
                    **({"cost_center": row["cost_center"]} if row["cost_center"] else {}),
                    **({"item_code": row["item_code"]} if row["item_code"] else {}),
                    **({"uom": row["uom"]} if row["uom"] else {}),
                    **({"stock_uom": row["stock_uom"]} if row["stock_uom"] else {}),
                    **({"project": row["project"]} if row["project"] else {}),
                }
                for row in self.financial_projection()["items"]
            ],
        }
        if header["due_date"]:
            document["due_date"] = header["due_date"]
        if header["credit_to"]:
            document["credit_to"] = header["credit_to"]
        if header["purchase_order"]:
            document["purchase_order"] = header["purchase_order"]
        if header["project"]:
            document["project"] = header["project"]
        taxes = self.financial_projection()["taxes"]
        if taxes:
            document["taxes"] = [
                {
                    "charge_type": row["charge_type"],
                    "account_head": row["account_head"],
                    "rate": row["rate"],
                    "tax_amount": row["tax_amount"],
                    "category": row["category"],
                    "add_deduct_tax": row["add_deduct_tax"],
                    "description": row["description"],
                }
                for row in taxes
            ]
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

    @field_validator("customer_id", "process_id", "object_key", "sha256", "filename")
    @classmethod
    def _required(cls, value: str, info: Any) -> str:
        if not isinstance(cast("object", value), str) or not value.strip():
            raise ValueError(f"{info.field_name} is required and must be non-empty")
        return value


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
    #: A human-readable label for who the workflow says prepared this work. It is not an identity and
    #: it authorizes nothing: any caller can write it. Authorization comes from the authenticated
    #: principal behind `prepared_by_assertion`, verified by the trusted verifier.
    prepared_by: str = "client-finance-agent"
    #: The authentication assertion of the principal that prepared the work, verified by the
    #: platform's identity verifier before any privileged operation. Absent means refused.
    prepared_by_assertion: str | None = None
    #: The authentication assertion of the principal that reviews the posting and its GL entries.
    #: Reviewing is a different permission from preparing, so it is a different principal.
    reviewed_by_assertion: str | None = None
    required_approver_role: str | None = None

    @model_validator(mode="after")
    def _document_belongs_to_this_request(self) -> "APInvoiceRequest":
        """The receipt and the request must name the same customer and the same process.

        Two identities in one payload is one too many unless they agree. A receipt for another
        customer, or from another process, is refused here - before any object is read, and before
        any adapter is asked to do anything - rather than being checked somewhere downstream.
        """
        if self.document.customer_id != self.customer_id:
            raise ValueError(
                "the document receipt belongs to a different customer than the request"
            )
        if self.document.process_id != self.process_id:
            raise ValueError(
                "the document receipt belongs to a different process than the request"
            )
        return self


class Decision(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"


class DecisionReference(BaseModel):
    """A pointer to a decision already recorded in the authoritative store.

    A signal carries no identity and no authority: it says which approval was decided and which
    recorded decision the sender believes it is. The workflow then loads the record and verifies it,
    so a forged signal can at most ask a question, never authorize a posting.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str
    decision: Decision
    decision_ref: str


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
    expires_at: str | None = None


class SiteBindingInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    customer_id: str
    site: str
    site_base_url: str
    secret_path: str
    legal_entity: str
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
    #: Every reason the effect did not match, so evidence keeps more than the first one.
    reasons: tuple[str, ...] = ()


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


class UnrepresentableDocument(Exception):
    """The document carries an accounting setting this platform does not model."""


#: Header settings that change what posts and that the payload does not express.
#: Source: erpnext/accounts/doctype/purchase_invoice/purchase_invoice.json at the pinned commit.
UNSUPPORTED_HEADER_FIELDS: dict[str, str] = {
    "is_return": "returns (debit notes) are not modelled",
    "return_against": "a return against another invoice is not modelled",
    "apply_tds": "tax withholding is not modelled",
    "tax_withholding_group": "tax withholding is not modelled",
    "is_internal_supplier": "inter-company invoicing is not modelled",
    "is_opening": "opening entries are not modelled",
    "update_stock": "stock-affecting invoices are not modelled",
    "is_subcontracted": "subcontracted invoices are not modelled",
    "apply_discount_on": "additional discounts are not modelled",
    "discount_amount": "additional discounts are not modelled",
    "additional_discount_percentage": "additional discounts are not modelled",
    "taxes_and_charges": "a taxes-and-charges template would override the approved tax rows",
    "tax_category": "a tax category would change the tax computed at posting time",
    "write_off_amount": "write-offs are not modelled",
    "write_off_account": "write-offs are not modelled",
    "amended_from": "amendments are not modelled",
    "on_hold": "held invoices are not modelled",
    "update_billed_amount_in_purchase_order": "billed-amount updates are not modelled",
    "update_billed_amount_in_purchase_receipt": "billed-amount updates are not modelled",
    "is_paid": "payment state is not part of the invoice",
    "auto_repeat": "recurring invoices are not modelled",
}

#: Item settings that change the GL effect and that the payload does not express.
UNSUPPORTED_ITEM_FIELDS: dict[str, str] = {
    "is_free_item": "free items are not modelled",
    "item_tax_template": "per-item tax templates would override the approved tax rows",
    "deferred_expense_account": "deferred expense is not modelled",
    "enable_deferred_expense": "deferred expense is not modelled",
    "is_fixed_asset": "fixed-asset purchases are not modelled",
    "asset_category": "fixed-asset purchases are not modelled",
    "warehouse": "stock movement is not modelled",
    "purchase_receipt": "receipt-linked items are not modelled",
    "discount_percentage": "item discounts are not modelled",
    "discount_amount": "item discounts are not modelled",
    "margin_type": "margin-based rates are not modelled",
    "margin_rate_or_amount": "margin-based rates are not modelled",
    "rate_with_margin": "margin-based rates are not modelled",
    "landed_cost_voucher_amount": "landed cost is not modelled",
    "batch_no": "batch tracking is not modelled",
    "serial_no": "serial tracking is not modelled",
    "delivered_by_supplier": "supplier delivery is not modelled",
}


def _is_set(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() not in ("", "0")
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value)) != 0
    if isinstance(value, (list, tuple, dict)):
        return len(cast("Collection[object]", value)) > 0
    return True


def unsupported_material_settings(document: Mapping[str, Any]) -> tuple[str, ...]:
    """Accounting settings present on a document that the payload cannot represent.

    The platform refuses these instead of dropping them: a setting it cannot express is a material
    fact it cannot verify, and an unverifiable posting is not an authorized one.
    """
    reasons: list[str] = []
    for field_name, reason in UNSUPPORTED_HEADER_FIELDS.items():
        if _is_set(document.get(field_name)):
            reasons.append(f"header.{field_name}: {reason}")
    for index, row in enumerate(document.get("items", []) or []):
        for field_name, reason in UNSUPPORTED_ITEM_FIELDS.items():
            if _is_set(row.get(field_name)):
                reasons.append(f"items[{index}].{field_name}: {reason}")
    for index, row in enumerate(document.get("taxes", []) or []):
        charge_type = str(row.get("charge_type") or "")
        if charge_type and charge_type != "On Net Total":
            reasons.append(
                f"taxes[{index}].charge_type: {charge_type} is not modelled"
            )
        add_deduct = str(row.get("add_deduct_tax") or "")
        if add_deduct and add_deduct != "Add":
            reasons.append(f"taxes[{index}].add_deduct_tax: {add_deduct} is not modelled")
        category = str(row.get("category") or "")
        if category and category != "Total":
            reasons.append(f"taxes[{index}].category: {category} is not modelled")
        for flag in ("included_in_print_rate", "dont_recompute_tax"):
            if _is_set(row.get(flag)):
                reasons.append(f"taxes[{index}].{flag}: this tax treatment is not modelled")
    return tuple(reasons)


def financial_projection_of_document(document: Mapping[str, Any]) -> dict[str, Any]:
    """The accounting content of a document ERPNext returned, in the approved payload's shape."""
    items: list[dict[str, Any]] = []
    for raw_row in cast("Sequence[object]", document.get("items") or []):
        row = cast("Mapping[str, Any]", raw_row)
        uom = _text(row.get("uom") or row.get("stock_uom"))
        rate = money_str(row.get("rate", 0))
        amount = money_str(row.get("amount", 0))
        items.append(
            {
                "item_code": _text(row.get("item_code")),
                "item_name": _text(row.get("item_name") or row.get("description")),
                "description": _text(row.get("description") or row.get("item_name")),
                "qty": qty_str(row.get("qty", 0)),
                "uom": uom,
                "stock_uom": _text(row.get("stock_uom") or uom),
                "rate": rate,
                "amount": amount,
                "net_rate": money_str(row.get("net_rate", rate)),
                "net_amount": money_str(row.get("net_amount", amount)),
                "expense_account": _text(row.get("expense_account")),
                "cost_center": _text(row.get("cost_center")),
                "project": _text(row.get("project")),
            }
        )
    taxes = [
        {
            "charge_type": _text(row.get("charge_type")),
            "account_head": _text(row.get("account_head")),
            "cost_center": _text(row.get("cost_center")),
            "rate": qty_str(row.get("rate", 0)),
            "tax_amount": money_str(row.get("tax_amount", 0)),
            "category": _text(row.get("category")),
            "add_deduct_tax": _text(row.get("add_deduct_tax")),
            "description": _text(row.get("description")),
        }
        for row in cast("Sequence[Mapping[str, Any]]", document.get("taxes") or [])
    ]
    net_total = sum((Decimal(row["amount"]) for row in items), Decimal("0"))
    grand_total = _decimal_or(document.get("grand_total"), net_total)
    tax_total = (
        sum((Decimal(row["tax_amount"]) for row in taxes), Decimal("0"))
        if taxes
        else grand_total - net_total
    )
    return {
        "doctype": "Purchase Invoice",
        "header": {
            "company": _text(document.get("company")),
            "supplier": _text(document.get("supplier")),
            "bill_no": _text(document.get("bill_no")),
            "bill_date": _date_text(document.get("bill_date")),
            "posting_date": _date_text(document.get("posting_date")),
            "due_date": _date_text(document.get("due_date")),
            "currency": _text(document.get("currency")).upper(),
            "conversion_rate": _rate_text(document.get("conversion_rate")),
            "credit_to": _text(document.get("credit_to")),
            "purchase_order": _text(document.get("purchase_order")),
            "project": _text(document.get("project")),
            "is_return": "1" if _is_set(document.get("is_return")) else "0",
            "update_stock": "1" if _is_set(document.get("update_stock")) else "0",
            "apply_tds": "1" if _is_set(document.get("apply_tds")) else "0",
        },
        "items": items,
        "taxes": taxes,
        "totals": {
            "net_total": money_str(net_total),
            "tax_total": money_str(tax_total),
            "grand_total": money_str(grand_total),
        },
    }


def first_projection_difference(
    expected: Mapping[str, Any], actual: Mapping[str, Any], path: str = ""
) -> str:
    """A human-readable location for the first accounting difference between two projections."""
    for key in sorted(set(expected) | set(actual)):
        left = expected.get(key)
        right = actual.get(key)
        where = f"{path}.{key}" if path else key
        if isinstance(left, Mapping) and isinstance(right, Mapping):
            found = first_projection_difference(
                cast("Mapping[str, Any]", left), cast("Mapping[str, Any]", right), where
            )
            if found:
                return found
            continue
        if isinstance(left, list) and isinstance(right, list):
            left_rows = cast("list[object]", left)
            right_rows = cast("list[object]", right)
            if len(left_rows) != len(right_rows):
                return (
                    f"{where}: {len(left_rows)} rows approved, {len(right_rows)} on the document"
                )
            for index, (one, other) in enumerate(zip(left_rows, right_rows)):
                if isinstance(one, Mapping) and isinstance(other, Mapping):
                    found = first_projection_difference(
                        cast("Mapping[str, Any]", one),
                        cast("Mapping[str, Any]", other),
                        f"{where}[{index}]",
                    )
                    if found:
                        return found
                elif one != other:
                    return f"{where}[{index}]: {one!r} approved, {other!r} on the document"
            continue
        if left != right:
            return f"{where}: {left!r} approved, {right!r} on the document"
    return ""


def approval_subject(
    payload: "SupplierInvoicePayload", *, process_id: str, workflow_id: str = ""
) -> dict[str, Any]:
    """The canonical snapshot a human approves: tenant and process identity plus accounting content."""
    return build_snapshot(
        payload.identity(process_id=process_id, workflow_id=workflow_id),
        payload.financial_projection(),
    )


def draft_matches_snapshot(
    approved_financial: Mapping[str, Any],
    draft: Mapping[str, Any],
    *,
    identity: ApprovalIdentity,
    payload_hash: str,
) -> tuple[bool, str]:
    """Compare a stored document against the approved snapshot, both directions.

    The approved snapshot is the authority, so nothing is rebuilt from a payload or a request here:
    the document either reproduces the approved financial content under the same identity, or it
    does not.
    """
    unsupported = unsupported_material_settings(draft)
    if unsupported:
        return False, (
            "the document carries an accounting setting the platform cannot verify: "
            + unsupported[0]
        )
    actual = financial_projection_of_document(draft)
    difference = first_projection_difference(approved_financial, actual)
    if difference:
        return False, difference
    if snapshot_hash(build_snapshot(identity, actual)) != payload_hash:
        return False, "the document does not reproduce the approved snapshot"
    return True, "matches"


def draft_matches_approval(
    payload: "SupplierInvoicePayload",
    draft: Mapping[str, Any],
    *,
    process_id: str = "",
    workflow_id: str = "",
) -> tuple[bool, str]:
    """Compare the document ERPNext stored against the approved snapshot, both directions."""
    unsupported = unsupported_material_settings(draft)
    if unsupported:
        return False, "the document carries an accounting setting the platform cannot verify: " + (
            unsupported[0]
        )
    expected = payload.financial_projection()
    actual = financial_projection_of_document(draft)
    difference = first_projection_difference(expected, actual)
    if difference:
        return False, difference
    if approval_subject(payload, process_id=process_id, workflow_id=workflow_id) != build_snapshot(
        payload.identity(process_id=process_id, workflow_id=workflow_id), actual
    ):
        return False, "the document does not reproduce the approved snapshot"
    return True, "matches"


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _date_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def _rate_text(value: Any) -> str:
    if value is None:
        return "1.000000"
    return format(Decimal(str(value)).quantize(Decimal("0.000001")), "f")


def _decimal_or(value: Any, fallback: Decimal) -> Decimal:
    if value is None:
        return fallback
    try:
        return Decimal(str(value))
    except Exception:  # pragma: no cover - defensive
        return fallback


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
