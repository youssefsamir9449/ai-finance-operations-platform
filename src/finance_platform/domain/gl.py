"""The expected accounting effect of an approved Purchase Invoice.

A balanced journal can still be wrong: debits can equal credits while the expense, tax or payable
account, the party, the cost centre or the direction is wrong. This module computes the postings the
approved snapshot implies and compares them against the entries ERPNext actually created.

The rules are taken from the pinned source, not from memory:

    erpnext@58f9eef4af9a05a9a37e20d095716f0da49e7edf
    erpnext/accounts/doctype/purchase_invoice/services/gl_composer.py
      make_supplier_gl_entry  -> credit `credit_to`, party_type "Supplier", party = supplier,
                                 base grand total, project = document project
      make_item_gl_entries    -> debit each item's expense account for its base net amount,
                                 cost_center = item cost centre, project = item project or document
      make_tax_gl_entries     -> for category "Total"/"Valuation and Total": debit the tax account
                                 when add_deduct_tax is "Add", credit it otherwise, at tax cost centre
      merge_similar_entries   -> similar rows are merged, so comparison is per account/dimension key

Anything outside that supported set is refused rather than approximated: a treatment the platform
cannot reconcile is a posting it cannot verify, and an unverified posting is not an authorized one.

This is **not** reconciliation. It verifies one document this platform submitted. Detecting postings
made outside the platform is Gate C and remains unimplemented.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

SOURCE = (
    "erpnext@58f9eef4af9a05a9a37e20d095716f0da49e7edf:"
    "erpnext/accounts/doctype/purchase_invoice/services/gl_composer.py"
)

VOUCHER_TYPE = "Purchase Invoice"
#: ERPNext posts company-currency amounts at Currency precision, which is 2 decimals by default.
MONEY = Decimal("0.01")
#: A per-key tolerance for currency conversion rounding. ERPNext rounds base amounts independently
#: per row, so a converted invoice can differ from an exact product by one minor unit per row.
FX_TOLERANCE = Decimal("0.01")

#: GL Entry fields that carry accounting meaning for this voucher type.
SUPPORTED_ENTRY_FIELDS = frozenset(
    {
        "name",
        "account",
        "account_currency",
        "debit",
        "credit",
        "debit_in_account_currency",
        "credit_in_account_currency",
        "debit_in_transaction_currency",
        "credit_in_transaction_currency",
        "party_type",
        "party",
        "cost_center",
        "project",
        "voucher_type",
        "voucher_no",
        "against",
        "against_voucher",
        "against_voucher_type",
        "due_date",
        "is_cancelled",
        "is_opening",
        "remarks",
        "company",
        "posting_date",
        "transaction_currency",
        "transaction_exchange_rate",
    }
)

#: Document settings that would change the postings in a way this module does not model.
UNSUPPORTED_DOCUMENT_SETTINGS = {
    "is_return": "returns reverse the entries and are not modelled",
    "is_opening": "opening entries are not modelled",
    "update_stock": "stock-affecting invoices add inventory entries",
    "is_internal_supplier": "inter-company invoices add offsetting entries",
    "apply_tds": "tax withholding adds a payable adjustment",
    "taxes_and_charges": "a template would replace the approved tax rows",
    "write_off_amount": "write-offs add an adjustment entry",
    "additional_discount_percentage": "discounts change the item base amounts",
    "discount_amount": "discounts change the item base amounts",
}


class UnsupportedTreatment(Exception):
    """The approved document implies postings this module cannot reconcile."""


@dataclass(frozen=True)
class ExpectedEntry:
    """One posting the approved snapshot implies, aggregated per accounting key."""

    account: str
    side: str  # "debit" | "credit"
    amount: Decimal
    party_type: str = ""
    party: str = ""
    cost_center: str = ""
    project: str = ""

    def key(self) -> tuple[str, str, str, str, str, str]:
        return (
            self.account,
            self.side,
            self.party_type,
            self.party,
            self.cost_center,
            self.project,
        )


@dataclass(frozen=True)
class GLVerification:
    verified: bool
    reasons: tuple[str, ...] = ()
    expected_count: int = 0
    actual_count: int = 0

    @property
    def detail(self) -> str:
        return "expected accounting effect matched" if self.verified else "; ".join(self.reasons)


def _money(value: Any) -> Decimal:
    if value in (None, ""):
        return Decimal("0.00")
    try:
        return Decimal(str(value)).quantize(MONEY)
    except (InvalidOperation, ValueError) as exc:  # pragma: no cover - defensive
        raise UnsupportedTreatment(f"{value!r} is not a monetary amount") from exc


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _is_set(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() not in ("", "0")
    if isinstance(value, bool):
        return value
    try:
        return Decimal(str(value)) != 0
    except (InvalidOperation, ValueError):
        return True


def expected_gl(financial: Mapping[str, Any]) -> tuple[ExpectedEntry, ...]:
    """The postings the approved snapshot implies, aggregated the way ERPNext merges them."""
    header = financial.get("header") or {}
    for field_name, reason in UNSUPPORTED_DOCUMENT_SETTINGS.items():
        if _is_set(header.get(field_name)):
            raise UnsupportedTreatment(f"header.{field_name}: {reason}")

    rate = Decimal(str(header.get("conversion_rate") or "1"))
    if rate <= 0:
        raise UnsupportedTreatment("the conversion rate must be positive")

    payable = _text(header.get("credit_to"))
    supplier = _text(header.get("supplier"))
    company_project = _text(header.get("project"))
    if not payable:
        raise UnsupportedTreatment(
            "no payable account is part of the approved payload, so the creditor posting cannot be "
            "verified"
        )
    if not supplier:
        raise UnsupportedTreatment("the payload names no supplier, so the party cannot be verified")

    totals = financial.get("totals") or {}
    grand_total = _money(totals.get("grand_total"))
    if grand_total <= 0:
        raise UnsupportedTreatment("a zero or negative invoice cannot be reconciled")

    entries: list[ExpectedEntry] = [
        ExpectedEntry(
            account=payable,
            side="credit",
            amount=(grand_total * rate).quantize(MONEY),
            party_type="Supplier",
            party=supplier,
            cost_center="",
            project=company_project,
        )
    ]

    net_total = Decimal("0.00")
    for index, item in enumerate(financial.get("items") or []):
        account = _text(item.get("expense_account"))
        amount = _money(item.get("amount"))
        if not account:
            raise UnsupportedTreatment(f"items[{index}] has no expense account")
        net_total += amount
        entries.append(
            ExpectedEntry(
                account=account,
                side="debit",
                amount=(amount * rate).quantize(MONEY),
                cost_center=_text(item.get("cost_center")),
                project=_text(item.get("project")) or company_project,
            )
        )

    declared_net = _money(totals.get("net_total"))
    if declared_net != net_total:
        raise UnsupportedTreatment(
            f"the approved net total {declared_net} does not equal its item amounts {net_total}"
        )

    tax_total = Decimal("0.00")
    for index, tax in enumerate(financial.get("taxes") or []):
        account = _text(tax.get("account_head"))
        amount = _money(tax.get("tax_amount"))
        category = _text(tax.get("category"))
        treatment = _text(tax.get("add_deduct_tax"))
        if category not in ("", "Total"):
            raise UnsupportedTreatment(
                f"taxes[{index}].category: {category} posts to valuation or stock, which is not modelled"
            )
        if treatment not in ("", "Add", "Deduct"):
            raise UnsupportedTreatment(
                f"taxes[{index}].add_deduct_tax: {treatment} is not modelled"
            )
        if not account:
            raise UnsupportedTreatment(f"taxes[{index}] has no account head")
        if amount == 0:
            continue
        tax_total += amount
        entries.append(
            ExpectedEntry(
                account=account,
                side="debit" if treatment in ("", "Add") else "credit",
                amount=(amount * rate).quantize(MONEY),
                cost_center=_text(tax.get("cost_center")),
                project=company_project,
            )
        )

    declared_tax = _money(totals.get("tax_total"))
    if declared_tax != tax_total:
        raise UnsupportedTreatment(
            f"the approved tax total {declared_tax} does not equal its tax rows {tax_total}"
        )
    if (net_total + tax_total).quantize(MONEY) != grand_total:
        raise UnsupportedTreatment(
            "the approved totals are internally inconsistent, so the expected effect is unknown"
        )

    return tuple(_merge(entries))


def _merge(entries: list[ExpectedEntry]) -> list[ExpectedEntry]:
    merged: dict[tuple[str, str, str, str, str, str], ExpectedEntry] = {}
    for entry in entries:
        existing = merged.get(entry.key())
        if existing is None:
            merged[entry.key()] = entry
        else:
            merged[entry.key()] = ExpectedEntry(
                account=existing.account,
                side=existing.side,
                amount=(existing.amount + entry.amount).quantize(MONEY),
                party_type=existing.party_type,
                party=existing.party,
                cost_center=existing.cost_center,
                project=existing.project,
            )
    return list(merged.values())


def _actual_key(row: Mapping[str, Any], side: str) -> tuple[str, str, str, str, str, str]:
    return (
        _text(row.get("account")),
        side,
        _text(row.get("party_type")),
        _text(row.get("party")),
        _text(row.get("cost_center")),
        _text(row.get("project")),
    )


def verify_gl(
    entries: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
    expected: tuple[ExpectedEntry, ...],
    *,
    company: str,
    voucher_no: str,
    voucher_type: str = VOUCHER_TYPE,
) -> GLVerification:
    """Compare the GL ERPNext created against the effect the approval implies."""
    reasons: list[str] = []
    active: list[Mapping[str, Any]] = []
    for index, row in enumerate(entries):
        unknown = set(row) - SUPPORTED_ENTRY_FIELDS
        if unknown:
            reasons.append(
                f"entry {index} carries fields this contract does not model: "
                + ", ".join(sorted(unknown))
            )
        if _is_set(row.get("is_cancelled")):
            continue
        if _text(row.get("voucher_type")) not in ("", voucher_type):
            reasons.append(
                f"entry {index} belongs to {row.get('voucher_type')}, not {voucher_type}"
            )
            continue
        if _text(row.get("voucher_no")) not in ("", voucher_no):
            reasons.append(f"entry {index} belongs to voucher {row.get('voucher_no')}")
            continue
        if _text(row.get("company")) not in ("", company):
            reasons.append(f"entry {index} belongs to company {row.get('company')}")
            continue
        if _is_set(row.get("is_opening")):
            reasons.append(f"entry {index} is an opening entry")
            continue
        party_type = _text(row.get("party_type"))
        if party_type not in ("", "Supplier"):
            reasons.append(f"entry {index} carries party type {party_type}")
        against_type = _text(row.get("against_voucher_type"))
        if against_type and against_type != voucher_type:
            reasons.append(f"entry {index} is against a {against_type}")
        active.append(row)

    actual: dict[tuple[str, str, str, str, str, str], Decimal] = {}
    seen_rows: set[tuple[str, str, str, str, str, str, Decimal]] = set()
    for index, row in enumerate(active):
        debit = _money(row.get("debit"))
        credit = _money(row.get("credit"))
        if debit < 0 or credit < 0:
            reasons.append(f"entry {index} carries a negative amount")
        if debit and credit:
            reasons.append(f"entry {index} has both a debit and a credit")
            continue
        if not debit and not credit:
            reasons.append(f"entry {index} has no amount")
            continue
        side = "debit" if debit else "credit"
        amount = debit or credit
        if Decimal(str(row.get("debit") if debit else row.get("credit"))).as_tuple().exponent < -2:
            reasons.append(f"entry {index} carries more precision than the company currency allows")
        key = _actual_key(row, side)
        signature = (*key, amount)
        if signature in seen_rows:
            reasons.append(
                f"entry {index} duplicates another entry for {key[0]} ({side} {amount})"
            )
        seen_rows.add(signature)
        actual[key] = (actual.get(key, Decimal("0.00")) + amount).quantize(MONEY)

    expected_map = {entry.key(): entry for entry in expected}
    for key, entry in expected_map.items():
        if key not in actual:
            reasons.append(
                f"missing posting: {entry.side} {entry.amount} to {entry.account}"
                + (f" for {entry.party}" if entry.party else "")
                + (f" at cost centre {entry.cost_center}" if entry.cost_center else "")
            )
    for key, amount in actual.items():
        entry = expected_map.get(key)
        if entry is None:
            reasons.append(
                f"unexpected posting: {key[1]} {amount} to {key[0]}"
                + (f" for {key[3]}" if key[3] else "")
                + (f" at cost centre {key[4]}" if key[4] else "")
            )
            continue
        if abs(amount - entry.amount) > FX_TOLERANCE:
            reasons.append(
                f"amount differs for {entry.side} {entry.account}: expected {entry.amount}, "
                f"posted {amount}"
            )

    debits = sum((amount for key, amount in actual.items() if key[1] == "debit"), Decimal("0"))
    credits = sum((amount for key, amount in actual.items() if key[1] == "credit"), Decimal("0"))
    if debits != credits:
        reasons.append(f"the journal does not balance: debits {debits}, credits {credits}")

    return GLVerification(
        verified=not reasons,
        reasons=tuple(reasons),
        expected_count=len(expected),
        actual_count=len(active),
    )


__all__ = [
    "ExpectedEntry",
    "GLVerification",
    "SOURCE",
    "SUPPORTED_ENTRY_FIELDS",
    "UnsupportedTreatment",
    "VOUCHER_TYPE",
    "expected_gl",
    "verify_gl",
]
