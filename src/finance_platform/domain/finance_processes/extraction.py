"""The typed boundary between extracted document content and normalized finance data.

Docling returns text, tables and layout. Finance needs named fields with a confidence and a source.
Nothing downstream may read raw extraction text as instructions, and nothing here computes money:
the amounts are compared, not recalculated, and the deterministic rules in `domain/policies.py`
remain the arithmetic authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping

from finance_platform.domain.finance_processes.ap_invoice import ExtractedDocument


class ExtractionIncomplete(RuntimeError):
    """A required field could not be corroborated from the document."""


@dataclass(frozen=True)
class FieldEvidence:
    field: str
    value: str
    confidence: float
    corroborated: bool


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

    @property
    def complete(self) -> bool:
        return all(field.corroborated for field in self.fields)

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(field.field for field in self.fields if not field.corroborated)

    @property
    def minimum_confidence(self) -> float:
        return min((field.confidence for field in self.fields), default=0.0)


def _normalise_text(text: str) -> str:
    return " ".join(text.replace(",", "").split()).lower()


def _corroborate(value: str, haystack: str) -> bool:
    needle = _normalise_text(value)
    return bool(needle) and needle in haystack


REQUIRED_FIELDS: tuple[str, ...] = (
    "supplier_invoice_number",
    "currency",
    "grand_total",
)


def normalise_extraction(
    extracted: ExtractedDocument,
    *,
    declared: Mapping[str, str],
    required: tuple[str, ...] = REQUIRED_FIELDS,
    minimum_confidence: float = 1.0,
) -> NormalizedInvoice:
    """Corroborate each declared field against the extracted text.

    This is deliberately not a parser: it establishes whether the values the pipeline proposes are
    actually present in the document, and refuses to continue when they are not. A real extractor
    replaces `declared` with Docling-derived candidates; the boundary and its refusal semantics stay
    the same.
    """
    haystack = _normalise_text(extracted.text)
    fields: list[FieldEvidence] = []
    warnings: list[str] = []
    for name, value in declared.items():
        ok = _corroborate(str(value), haystack)
        fields.append(
            FieldEvidence(field=name, value=str(value), confidence=1.0 if ok else 0.0, corroborated=ok)
        )
        if not ok:
            warnings.append(f"{name} was not found in the extracted text")

    normalised = NormalizedInvoice(
        source_sha256=extracted.source_sha256,
        engine=extracted.engine,
        engine_version=extracted.engine_version,
        supplier_ref=str(declared.get("supplier_ref", "")),
        supplier_invoice_number=str(declared.get("supplier_invoice_number", "")),
        invoice_date=str(declared.get("invoice_date", "")),
        currency=str(declared.get("currency", "")),
        net_total=Decimal(str(declared.get("net_total", "0"))),
        tax_total=Decimal(str(declared.get("tax_total", "0"))),
        grand_total=Decimal(str(declared.get("grand_total", "0"))),
        fields=tuple(fields),
        warnings=tuple(warnings),
    )
    missing_required = [name for name in required if name in normalised.missing]
    if missing_required or normalised.minimum_confidence < minimum_confidence:
        raise ExtractionIncomplete(
            "required fields not corroborated: " + ", ".join(missing_required or list(normalised.missing))
        )
    return normalised
