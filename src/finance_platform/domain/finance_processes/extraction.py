"""The typed boundary between extracted document content and normalized finance data.

Docling returns text, tables and layout. Finance needs named fields with evidence and a source. The
document is the authority for the fields this module can read: when it states a value, that value is
used, and a claim in the request that disagrees is a conflict for a human to settle, never something
the pipeline silently prefers. When the document states nothing, the claim is used only if it is
literally present in the text; otherwise the field is missing and the process stops for review.

Nothing here computes money: the amounts are read and compared, never recalculated, and the
deterministic rules in `domain/policies.py` remain the arithmetic authority. A bounded agent may flag
anomalies; it may never supply an amount.

This is a labelled-field reader, not an invoice-understanding model. It handles the layout the tests
describe and refuses everything else, which is the honest boundary until a real parser is validated on
a corpus.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping

from finance_platform.domain.finance_processes.ap_invoice import ExtractedDocument


class ExtractionIncomplete(RuntimeError):
    """A required field could not be established from the document."""


class ExtractionConflict(RuntimeError):
    """The document states a value that disagrees with the value being proposed."""


class ExtractionAmbiguous(RuntimeError):
    """The document states more than one value for the same field."""


@dataclass(frozen=True)
class FieldEvidence:
    field: str
    value: str
    confidence: float
    corroborated: bool
    #: Where the value came from: the document, the request, or a named human correction.
    origin: str = "declared"
    #: The text the value was read from, or "" when nothing was found. Never invented.
    source_excerpt: str = ""


@dataclass(frozen=True)
class NormalizedInvoice:
    source_sha256: str
    engine: str
    engine_version: str
    supplier_ref: str
    supplier_invoice_number: str
    invoice_date: str
    currency: str
    net_total: Decimal
    tax_total: Decimal
    grand_total: Decimal
    fields: tuple[FieldEvidence, ...]
    warnings: tuple[str, ...] = ()
    corrections: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return all(field.corroborated for field in self.fields)

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(field.field for field in self.fields if not field.corroborated)

    @property
    def minimum_confidence(self) -> float:
        return min((field.confidence for field in self.fields), default=0.0)


REQUIRED_FIELDS: tuple[str, ...] = (
    "supplier_invoice_number",
    "currency",
    "grand_total",
)

#: The fields this reader supports. Anything else stays a declared value with no document evidence.
SUPPORTED_FIELDS: tuple[str, ...] = (
    "supplier_ref",
    "supplier_invoice_number",
    "invoice_date",
    "currency",
    "net_total",
    "tax_total",
    "grand_total",
)

_LABELS: dict[str, tuple[str, ...]] = {
    "supplier_invoice_number": (r"invoice\s*(?:no\.?|number|#)", r"\binv\b"),
    "invoice_date": (r"invoice\s*date", r"\bdate\b"),
    "currency": (r"\bcurrency\b",),
    "net_total": (r"\bnet\b", r"subtotal", r"sub-total"),
    "tax_total": (r"\btax\b", r"\bvat\b"),
    "grand_total": (r"grand\s*total", r"total\s*due", r"\btotal\b"),
    "supplier_ref": (r"\bsupplier\b", r"\bfrom\b", r"\bvendor\b"),
}

_AMOUNT = re.compile(r"-?\d{1,3}(?:[,.]\d{3})*(?:[.,]\d{1,4})?|-?\d+(?:[.,]\d{1,4})?")
_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b|\b(\d{1,2}[/.]\d{1,2}[/.]\d{2,4})\b")
_CURRENCY = re.compile(r"\b([A-Z]{3})\b")
#: ISO-4217 codes this reader recognises. An unrecognised code falls back to the declared value, and
#: to human review when that is not present either.
KNOWN_CURRENCIES = frozenset(
    {
        "AED", "AUD", "BHD", "BRL", "CAD", "CHF", "CNY", "DKK", "DZD", "EGP", "EUR", "GBP",
        "HKD", "INR", "JOD", "JPY", "KES", "KWD", "LYD", "MAD", "MXN", "NGN", "NOK", "NZD",
        "OMR", "PKR", "QAR", "SAR", "SDG", "SEK", "SGD", "TND", "TRY", "USD", "ZAR",
    }
)


def _normalise_text(text: str) -> str:
    return " ".join(text.split()).lower()


def _corroborate(value: str, haystack: str) -> bool:
    needle = _normalise_text(value).replace(",", "")
    return bool(needle) and needle in haystack.replace(",", "")


def _read_amounts(line: str) -> list[str]:
    values = []
    for match in _AMOUNT.finditer(line):
        token = match.group(0)
        if re.fullmatch(r"\d{1,2}[/.]\d{1,2}[/.]\d{2,4}", token):
            continue
        values.append(token)
    return values


def _candidates(text: str) -> dict[str, list[tuple[str, str]]]:
    """Read labelled values from the text. Returns field -> [(value, source line)].

    Each field has one explicit extractor. A line can carry several labels, so each extractor looks
    only at the text that follows its own label.
    """
    found: dict[str, list[tuple[str, str]]] = {name: [] for name in SUPPORTED_FIELDS}

    def after(pattern: str, line: str) -> str:
        match = re.search(pattern, line, re.I)
        return line[match.end() :] if match else ""

    for raw_line in text.splitlines() or [text]:
        line = raw_line.strip()
        if not line:
            continue

        tail = after(r"\binvoice\b\s*(?:no\.?|number|#)?", line) or after(
            r"\binv\b\s*[:#]", line
        )
        match = re.search(r"[:#]?\s*([A-Za-z0-9][\w\-/]*)", tail) if tail else None
        if match and any(char.isdigit() for char in match.group(1)):
            found["supplier_invoice_number"].append((match.group(1), line))

        tail = after(r"\b(?:invoice\s*date|dated|date)\b", line)
        match = (_DATE.search(tail) if tail else None) or _DATE.search(line)
        if match:
            found["invoice_date"].append((match.group(0), line))

        for token in _CURRENCY.findall(line):
            if token in KNOWN_CURRENCIES:
                found["currency"].append((token, line))
                break

        tail = after(r"\b(?:supplier|vendor|from)\b", line)
        match = re.search(r"[:#-]?\s*([A-Za-z0-9][\w\-/]{0,40})", tail) if tail else None
        if match:
            found["supplier_ref"].append((match.group(1), line))

        for field_name, pattern in (
            ("grand_total", r"\bgrand\s*total\b|\btotal\s*due\b|\btotal\b"),
            ("net_total", r"\bnet\s*(?:total|amount)?\b|\bsubtotal\b|\bsub-total\b"),
            ("tax_total", r"\b(?:tax|vat)\b"),
        ):
            tail = after(pattern, line)
            amounts = _read_amounts(tail) if tail else []
            if amounts:
                found[field_name].append((amounts[0], line))
    return found


def _decimal(value: str) -> Decimal:
    cleaned = value.replace(",", "") if value.count(",") and "." in value else value.replace(",", ".")
    return Decimal(cleaned)


def normalise_extraction(
    extracted: ExtractedDocument,
    *,
    declared: Mapping[str, str],
    required: tuple[str, ...] = REQUIRED_FIELDS,
    minimum_confidence: float = 1.0,
    expected_sha256: str | None = None,
) -> NormalizedInvoice:
    """Establish the typed values, preferring what the document states over what was claimed."""
    if expected_sha256 and expected_sha256 != extracted.source_sha256:
        raise ExtractionIncomplete(
            "the extracted document hash does not match the document that was received"
        )
    haystack = _normalise_text(extracted.text)
    candidates = _candidates(extracted.text)
    evidence: list[FieldEvidence] = []
    values: dict[str, str] = {}
    warnings: list[str] = []

    for field_name in SUPPORTED_FIELDS:
        claimed = str(declared.get(field_name, ""))
        found = candidates.get(field_name, [])
        distinct = {value for value, _line in found}
        if len(distinct) > 1:
            # More than one value for the same field: the document is not readable enough to trust.
            evidence.append(
                FieldEvidence(
                    field=field_name,
                    value=claimed,
                    confidence=0.0,
                    corroborated=False,
                    origin="declared",
                    source_excerpt=" | ".join(sorted(distinct))[:200],
                )
            )
            warnings.append(
                f"{field_name} appears with more than one value in the document: "
                + ", ".join(sorted(distinct))
            )
            continue
        if found:
            value, source = found[0]
            if claimed and not _same_value(field_name, value, claimed):
                raise ExtractionConflict(
                    f"{field_name}: the document states {value!r} but {claimed!r} was proposed"
                )
            values[field_name] = value
            evidence.append(
                FieldEvidence(
                    field=field_name,
                    value=value,
                    confidence=1.0,
                    corroborated=True,
                    origin="document",
                    source_excerpt=source[:200],
                )
            )
            continue
        # The document states nothing: the claim is usable only if it is literally present.
        ok = _corroborate(claimed, haystack)
        if ok:
            values[field_name] = claimed
        evidence.append(
            FieldEvidence(
                field=field_name,
                value=claimed,
                confidence=1.0 if ok else 0.0,
                corroborated=ok,
                origin="declared",
                source_excerpt="",
            )
        )
        if not ok:
            warnings.append(f"{field_name} was not found in the extracted text")

    normalised = NormalizedInvoice(
        source_sha256=extracted.source_sha256,
        engine=extracted.engine,
        engine_version=extracted.engine_version,
        supplier_ref=values.get("supplier_ref", ""),
        supplier_invoice_number=values.get("supplier_invoice_number", ""),
        invoice_date=_iso_date(values.get("invoice_date", "")),
        currency=values.get("currency", "").upper(),
        net_total=_to_decimal(values.get("net_total", "0")),
        tax_total=_to_decimal(values.get("tax_total", "0")),
        grand_total=_to_decimal(values.get("grand_total", "0")),
        fields=tuple(evidence),
        warnings=tuple(warnings),
    )
    missing_required = [name for name in required if name in normalised.missing]
    required_confidence = min(
        (field.confidence for field in normalised.fields if field.field in required),
        default=0.0,
    )
    if missing_required or required_confidence < minimum_confidence:
        raise ExtractionIncomplete(
            "required fields not established: "
            + ", ".join(missing_required or list(normalised.missing))
        )
    return normalised


def apply_human_correction(
    normalised: NormalizedInvoice,
    *,
    field: str,
    value: str,
    principal: str,
    reason: str,
) -> NormalizedInvoice:
    """Record an attributable human correction of one field.

    A correction is the only way a value the document did not support can reach an approval, and it
    carries the person and the reason into the evidence.
    """
    if field not in SUPPORTED_FIELDS:
        raise ExtractionIncomplete(f"{field} is not a correctable field")
    if not principal or not reason:
        raise ExtractionIncomplete("a correction requires a named person and a reason")
    updated = []
    seen = False
    for item in normalised.fields:
        if item.field != field:
            updated.append(item)
            continue
        seen = True
        updated.append(
            FieldEvidence(
                field=field,
                value=value,
                confidence=1.0,
                corroborated=True,
                origin=f"human:{principal}",
                source_excerpt=f"{reason} (corrected by {principal})"[:200],
            )
        )
    if not seen:
        updated.append(
            FieldEvidence(
                field=field,
                value=value,
                confidence=1.0,
                corroborated=True,
                origin=f"human:{principal}",
                source_excerpt=f"{reason} (corrected by {principal})"[:200],
            )
        )
    overrides: dict[str, object] = {}
    if field in ("supplier_ref", "supplier_invoice_number", "currency"):
        overrides[field] = value
    elif field == "invoice_date":
        overrides[field] = _iso_date(value)
    else:
        overrides[field] = _to_decimal(value)
    return replace(
        normalised,
        fields=tuple(updated),
        corrections=(*normalised.corrections, f"{field}={value} by {principal}: {reason}"),
        **overrides,
    )


def _same_value(field: str, found: str, claimed: str) -> bool:
    if field in ("net_total", "tax_total", "grand_total"):
        try:
            return _decimal(found) == _decimal(claimed)
        except (InvalidOperation, ValueError):
            return False
    if field == "invoice_date":
        return _iso_date(found) == _iso_date(claimed)
    if field == "currency":
        return found.strip().upper() == claimed.strip().upper()
    return _normalise_text(found) == _normalise_text(claimed)


def _iso_date(value: str) -> str:
    if not value:
        return ""
    match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", value.strip())
    if match:
        return value.strip()
    match = re.fullmatch(r"(\d{1,2})[/.](\d{1,2})[/.](\d{2,4})", value.strip())
    if match:
        day, month, year = match.groups()
        year = year if len(year) == 4 else f"20{year}"
        return f"{year}-{int(month):02d}-{int(day):02d}"
    return value.strip()


def _to_decimal(value: str) -> Decimal:
    try:
        return _decimal(value) if value else Decimal("0")
    except (InvalidOperation, ValueError):
        raise ExtractionIncomplete(f"{value!r} is not an amount") from None


__all__ = [
    "ExtractionAmbiguous",
    "ExtractionConflict",
    "ExtractionIncomplete",
    "FieldEvidence",
    "NormalizedInvoice",
    "REQUIRED_FIELDS",
    "SUPPORTED_FIELDS",
    "apply_human_correction",
    "normalise_extraction",
]
