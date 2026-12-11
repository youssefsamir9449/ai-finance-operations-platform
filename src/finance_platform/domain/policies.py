"""Deterministic accounts-payable rules.

Pure functions over `Decimal`. No network, no clock, no model output: the same payload and context
always produce the same report, which is what makes an approval reproducible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum

from finance_platform.domain.finance_processes.ap_invoice import SupplierInvoicePayload


class RuleOutcome(str, Enum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class RuleResult:
    rule: str
    outcome: RuleOutcome
    detail: str = ""

    @property
    def failed(self) -> bool:
        return self.outcome is RuleOutcome.FAIL


@dataclass(frozen=True)
class ValidationPolicy:
    amount_tolerance: Decimal = Decimal("0.01")
    tax_tolerance: Decimal = Decimal("0.01")
    po_tolerance_percent: Decimal = Decimal("2.0")
    approval_threshold: Decimal = Decimal("5000")
    require_purchase_order: bool = False


@dataclass(frozen=True)
class ValidationContext:
    known_supplier_refs: frozenset[str] = frozenset()
    existing_invoice_numbers: frozenset[str] = frozenset()
    company_currency: str = ""
    closed_periods: frozenset[str] = frozenset()
    purchase_order_total: Decimal | None = None


@dataclass(frozen=True)
class ValidationReport:
    results: tuple[RuleResult, ...] = field(default_factory=tuple)

    @property
    def failures(self) -> tuple[RuleResult, ...]:
        return tuple(result for result in self.results if result.outcome is RuleOutcome.FAIL)

    @property
    def warnings(self) -> tuple[RuleResult, ...]:
        return tuple(result for result in self.results if result.outcome is RuleOutcome.WARN)

    @property
    def passed(self) -> bool:
        return not self.failures

    def outcome_of(self, rule: str) -> RuleOutcome | None:
        for result in self.results:
            if result.rule == rule:
                return result.outcome
        return None


def _line_arithmetic(
    payload: SupplierInvoicePayload, _: ValidationContext, policy: ValidationPolicy
) -> RuleResult:
    for index, line in enumerate(payload.lines, start=1):
        expected = line.quantity * line.unit_price
        if abs(expected - line.net_amount) > policy.amount_tolerance:
            return RuleResult(
                "line_arithmetic",
                RuleOutcome.FAIL,
                f"line {index}: {line.quantity} x {line.unit_price} = {expected}, "
                f"document says {line.net_amount}",
            )
    return RuleResult("line_arithmetic", RuleOutcome.PASS)


def _tax_recomputation(
    payload: SupplierInvoicePayload, _: ValidationContext, policy: ValidationPolicy
) -> RuleResult:
    for index, line in enumerate(payload.lines, start=1):
        expected = (line.net_amount * line.tax_rate / Decimal("100")).quantize(
            Decimal("0.01")
        )
        if abs(expected - line.tax_amount) > policy.tax_tolerance:
            return RuleResult(
                "tax_recomputation",
                RuleOutcome.FAIL,
                f"line {index}: {line.tax_rate}% of {line.net_amount} is {expected}, "
                f"document says {line.tax_amount}",
            )
    return RuleResult("tax_recomputation", RuleOutcome.PASS)


def _grand_total(
    payload: SupplierInvoicePayload, _: ValidationContext, policy: ValidationPolicy
) -> RuleResult:
    net = sum((line.net_amount for line in payload.lines), Decimal("0"))
    tax = sum((line.tax_amount for line in payload.lines), Decimal("0"))
    if abs(net - payload.net_total) > policy.amount_tolerance:
        return RuleResult(
            "grand_total",
            RuleOutcome.FAIL,
            f"line net {net} does not match stated net {payload.net_total}",
        )
    if abs(tax - payload.tax_total) > policy.tax_tolerance:
        return RuleResult(
            "grand_total",
            RuleOutcome.FAIL,
            f"line tax {tax} does not match stated tax {payload.tax_total}",
        )
    if abs((net + tax) - payload.grand_total) > policy.amount_tolerance:
        return RuleResult(
            "grand_total",
            RuleOutcome.FAIL,
            f"net {net} plus tax {tax} does not match grand total {payload.grand_total}",
        )
    return RuleResult("grand_total", RuleOutcome.PASS)


def _currency_consistency(
    payload: SupplierInvoicePayload, context: ValidationContext, _: ValidationPolicy
) -> RuleResult:
    if context.company_currency and payload.currency != context.company_currency:
        return RuleResult(
            "currency_consistency",
            RuleOutcome.FAIL,
            f"invoice currency {payload.currency} differs from company currency "
            f"{context.company_currency}; an explicit FX rate is required",
        )
    return RuleResult("currency_consistency", RuleOutcome.PASS)


def _required_fields(
    payload: SupplierInvoicePayload, _: ValidationContext, __: ValidationPolicy
) -> RuleResult:
    missing = [
        name
        for name, value in (
            ("supplier_ref", payload.supplier_ref),
            ("supplier_invoice_number", payload.supplier_invoice_number),
            ("currency", payload.currency),
            ("legal_entity", payload.legal_entity),
            ("document_sha256", payload.document_sha256),
        )
        if not value
    ]
    if not payload.lines:
        missing.append("lines")
    if missing:
        return RuleResult(
            "required_fields", RuleOutcome.FAIL, "missing: " + ", ".join(missing)
        )
    return RuleResult("required_fields", RuleOutcome.PASS)


def _duplicate_invoice(
    payload: SupplierInvoicePayload, context: ValidationContext, _: ValidationPolicy
) -> RuleResult:
    if payload.supplier_invoice_number in context.existing_invoice_numbers:
        return RuleResult(
            "duplicate_invoice",
            RuleOutcome.FAIL,
            f"invoice {payload.supplier_invoice_number} already exists in this Site",
        )
    return RuleResult("duplicate_invoice", RuleOutcome.PASS)


def _supplier_known(
    payload: SupplierInvoicePayload, context: ValidationContext, _: ValidationPolicy
) -> RuleResult:
    if not context.known_supplier_refs:
        return RuleResult(
            "supplier_known",
            RuleOutcome.WARN,
            "supplier list was not loaded; supplier existence is unverified",
        )
    if payload.supplier_ref not in context.known_supplier_refs:
        return RuleResult(
            "supplier_known",
            RuleOutcome.FAIL,
            f"supplier {payload.supplier_ref} does not exist in this Site",
        )
    return RuleResult("supplier_known", RuleOutcome.PASS)


def _period_open(
    payload: SupplierInvoicePayload, context: ValidationContext, _: ValidationPolicy
) -> RuleResult:
    period = payload.invoice_date.strftime("%Y-%m")
    if period in context.closed_periods:
        return RuleResult(
            "period_open",
            RuleOutcome.FAIL,
            f"accounting period {period} is closed in this Site",
        )
    return RuleResult("period_open", RuleOutcome.PASS)


def _purchase_order_tolerance(
    payload: SupplierInvoicePayload, context: ValidationContext, policy: ValidationPolicy
) -> RuleResult:
    if payload.purchase_order_ref is None:
        if policy.require_purchase_order:
            return RuleResult(
                "po_tolerance", RuleOutcome.FAIL, "a purchase order is required"
            )
        return RuleResult("po_tolerance", RuleOutcome.PASS, "no purchase order referenced")
    if context.purchase_order_total is None:
        return RuleResult(
            "po_tolerance",
            RuleOutcome.WARN,
            "purchase order referenced but its total was not loaded",
        )
    allowed = context.purchase_order_total * (
        Decimal("1") + policy.po_tolerance_percent / Decimal("100")
    )
    if payload.grand_total > allowed:
        return RuleResult(
            "po_tolerance",
            RuleOutcome.FAIL,
            f"invoice total {payload.grand_total} exceeds purchase order "
            f"{context.purchase_order_total} plus {policy.po_tolerance_percent}%",
        )
    return RuleResult("po_tolerance", RuleOutcome.PASS)


def _approval_threshold(
    payload: SupplierInvoicePayload, _: ValidationContext, policy: ValidationPolicy
) -> RuleResult:
    if payload.grand_total >= policy.approval_threshold:
        return RuleResult(
            "approval_threshold",
            RuleOutcome.WARN,
            f"total {payload.grand_total} crosses the {policy.approval_threshold} "
            "threshold; a named approver is required",
        )
    return RuleResult("approval_threshold", RuleOutcome.PASS)


RULES = (
    _required_fields,
    _line_arithmetic,
    _tax_recomputation,
    _grand_total,
    _currency_consistency,
    _duplicate_invoice,
    _supplier_known,
    _period_open,
    _purchase_order_tolerance,
    _approval_threshold,
)


def validate_supplier_invoice(
    payload: SupplierInvoicePayload,
    context: ValidationContext | None = None,
    policy: ValidationPolicy | None = None,
) -> ValidationReport:
    """Run every rule in a fixed order and collect the outcomes."""
    context = context or ValidationContext()
    policy = policy or ValidationPolicy()
    results = tuple(rule(payload, context, policy) for rule in RULES)
    return ValidationReport(results=results)
