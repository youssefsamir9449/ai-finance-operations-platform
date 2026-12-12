"""The typed boundary between extracted document content and normalized finance data.

Docling returns text, tables and layout. Finance needs named fields with evidence and a source. The
document is the authority for the fields this module can read: when it states a value, that value is
used, and a claim in the request that disagrees is a conflict for a human to settle, never something
the pipeline silently prefers.

What the document does not state is not filled in from anywhere else. A claim the document does not
support stops the process for review, because a value that is merely present somewhere in unlabelled
text is not an accounting fact. The request is a claim to be compared against the document; it is
never a fallback for a value the document failed to establish.

Nothing here computes money: the amounts are read and compared, never recalculated, and the
deterministic rules in `domain/policies.py` remain the arithmetic authority. A bounded agent may flag
anomalies; it may never supply an amount.

This is a labelled-field reader with one bounded line-table layout, not an invoice-understanding
model. It handles the layout described below and refuses everything else, which is the honest
boundary until a real parser is validated on a corpus.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict

from finance_platform.domain.finance_processes.ap_invoice import ExtractedDocument
from finance_platform.domain.ids import utcnow
from finance_platform.security.context import ActorKind, Permission
from finance_platform.security.identity import PrincipalClaims


class ExtractionIncomplete(RuntimeError):
    """A required field could not be established from the document."""


class ExtractionConflict(RuntimeError):
    """The document states a value that disagrees with the value being proposed."""


class ExtractionAmbiguous(RuntimeError):
    """The document states more than one value for the same field."""


class UnsupportedLineData(ExtractionIncomplete):
    """The document's lines are not in a layout this reader supports."""


class FieldEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    value: str
    confidence: float
    corroborated: bool
    #: Where the value came from: "document", "config:<source>", "human:<principal>" or "absent".
    origin: str = "absent"
    #: The text the value was read from, or "" when nothing was found. Never invented.
    source_excerpt: str = ""


class NormalizedLine(BaseModel):
    """One invoice line, with the document text each field was read from."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    description: str
    quantity: Decimal
    unit_price: Decimal
    net_amount: Decimal
    tax_rate: Decimal
    tax_amount: Decimal
    source_excerpt: str = ""
    evidence: tuple[FieldEvidence, ...] = ()

    def field_origins(self) -> dict[str, str]:
        return {item.field: item.origin for item in self.evidence}


class HumanCorrection(BaseModel):
    """An attributable correction of one field, bound to the document it corrects."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    previous_value: str
    new_value: str
    principal_id: str
    principal_method: str
    customer_id: str
    site: str
    process_id: str
    document_sha256: str
    reason: str
    corrected_at: str
    authorization: dict[str, str] = {}


class NormalizedInvoice(BaseModel):
    """The authoritative typed input for the payload.

    It travels through the workflow as an activity result, so it must survive serialization without
    losing a field: nothing about it lives in an activity instance, a cache or a module global.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: The process and customer the record was produced for, so an activity reached another way
    #: cannot accept a record built for a different process.
    process_id: str = ""
    customer_id: str = ""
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
    lines: tuple[NormalizedLine, ...] = ()
    due_date: str = ""
    purchase_order_ref: str = ""
    fields: tuple[FieldEvidence, ...] = ()
    corrections: tuple[HumanCorrection, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        """Every field the system needs is established. Optional fields may legitimately be absent."""
        return (
            all(
                field.corroborated
                for field in self.fields
                if field.field in REQUIRED_FIELDS
            )
            and bool(self.lines)
        )

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(
            field.field
            for field in self.fields
            if field.field in REQUIRED_FIELDS and not field.corroborated
        )

    @property
    def minimum_confidence(self) -> float:
        return min(
            (
                field.confidence
                for field in self.fields
                if field.field in REQUIRED_FIELDS
            ),
            default=0.0,
        )

    def origin_of(self, field: str) -> str:
        for item in self.fields:
            if item.field == field:
                return item.origin
        return "absent"

    def origins(self) -> dict[str, str]:
        """Every header field's origin, for the evidence trail."""
        return {item.field: item.origin for item in self.fields}


#: Fields the platform needs to build and authorize the transaction. A field is required when the
#: system cannot build or authorize the transaction without it.
REQUIRED_FIELDS: tuple[str, ...] = (
    "supplier_ref",
    "supplier_invoice_number",
    "invoice_date",
    "currency",
    "net_total",
    "tax_total",
    "grand_total",
)

#: The header fields this reader supports. Anything else stays unestablished and unreachable.
SUPPORTED_FIELDS: tuple[str, ...] = (
    "supplier_ref",
    "supplier_invoice_number",
    "invoice_date",
    "currency",
    "net_total",
    "tax_total",
    "grand_total",
    "due_date",
    "purchase_order_ref",
)

#: Optional header fields: absent from the document means absent from the payload, not a fallback.
OPTIONAL_FIELDS: tuple[str, ...] = ("due_date", "purchase_order_ref")

_LABELS: dict[str, tuple[str, ...]] = {
    "supplier_invoice_number": (r"invoice\s*(?:no\.?|number|#)", r"\binv\b"),
    "invoice_date": (r"invoice\s*date", r"\bdated\b"),
    "due_date": (r"due\s*date", r"\bpayment\s*due\b"),
    "currency": (r"\bcurrency\b",),
    "net_total": (r"\bnet\s*(?:total|amount)\b", r"\bsub-?total\b"),
    "tax_total": (r"\b(?:tax|vat)\s*(?:total|amount)?\b",),
    "grand_total": (r"\bgrand\s*total\b", r"\btotal\s*due\b", r"\btotal\b"),
    "supplier_ref": (r"\bsupplier\b", r"\bvendor\b", r"\bfrom\b"),
    "purchase_order_ref": (r"\bpurchase\s*order\b", r"\bpo\s*(?:no\.?|number|#)"),
}

_AMOUNT = re.compile(r"-?\d{1,3}(?:[,.]\d{3})*(?:[.,]\d{1,4})?|-?\d+(?:[.,]\d{1,4})?")
_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b|\b(\d{1,2}[/.]\d{1,2}[/.]\d{2,4})\b")
_CURRENCY = re.compile(r"\b([A-Z]{3})\b")
#: ISO-4217 codes this reader recognises. An unrecognised code is not a currency the reader can
#: establish, so the field is unestablished and the process stops for review.
KNOWN_CURRENCIES = frozenset(
    {
        "AED", "AUD", "BHD", "BRL", "CAD", "CHF", "CNY", "DKK", "DZD", "EGP", "EUR", "GBP",
        "HKD", "INR", "JOD", "JPY", "KES", "KWD", "LYD", "MAD", "MXN", "NGN", "NOK", "NZD",
        "OMR", "PKR", "QAR", "SAR", "SDG", "SEK", "SGD", "TND", "TRY", "USD", "ZAR",
    }
)

#: The one line-table layout this reader supports. Every column must be labelled, and every row
#: must carry all of them: allocation is never inferred from a matching total.
LINE_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("description", ("description", "item", "line item")),
    ("quantity", ("qty", "quantity")),
    ("unit_price", ("unit price", "price", "rate")),
    ("net_amount", ("net amount", "net", "amount")),
    ("tax_rate", ("tax rate", "tax %", "vat rate", "vat %")),
    ("tax_amount", ("tax amount", "tax", "vat")),
)
_LINE_FIELD_LABELS = {
    "description": "description",
    "quantity": "quantity",
    "unit_price": "unit price",
    "net_amount": "net amount",
    "tax_rate": "tax rate",
    "tax_amount": "tax amount",
}


def _normalise_text(text: str) -> str:
    return " ".join(text.split()).lower()


def _read_amounts(line: str) -> list[str]:
    values: list[str] = []
    for match in _AMOUNT.finditer(line):
        token = match.group(0)
        if re.fullmatch(r"\d{1,2}[/.]\d{1,2}[/.]\d{2,4}", token):
            continue
        values.append(token)
    return values


def _after(patterns: tuple[str, ...], line: str) -> str:
    for pattern in patterns:
        match = re.search(pattern, line, re.I)
        if match:
            return line[match.end() :]
    return ""


#: Amount labels, most specific first. The earliest label on a line wins, and a specific label
#: always beats the bare word "total", so "Net total 100.00" never becomes the grand total.
_TOTAL_LABELS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("grand_total", (r"\bgrand\s*total\b", r"\btotal\s*due\b", r"\bamount\s*due\b")),
    ("net_total", (r"\bnet\s*(?:total|amount)\b", r"\bsub-?total\b")),
    ("tax_total", (r"\b(?:tax|vat)\s*(?:total|amount)?\b",)),
    ("grand_total", (r"\btotal\b",)),
)


def _total_candidate(line: str) -> tuple[str, str] | None:
    """The one labelled amount on a line, with the field it belongs to."""
    best: tuple[int, int, str, int] | None = None
    for order, (field_name, patterns) in enumerate(_TOTAL_LABELS):
        for pattern in patterns:
            match = re.search(pattern, line, re.I)
            if match is None:
                continue
            rank = (match.start(), order, field_name, match.end())
            if best is None or rank[:2] < best[:2]:
                best = rank
    if best is None:
        return None
    tail = line[best[3] :]
    amounts = _read_amounts(tail)
    return (best[2], amounts[0]) if amounts else None


def _candidates(text: str) -> dict[str, list[tuple[str, str]]]:
    """Read labelled values from the text. Returns field -> [(value, source line)].

    A value only counts when it follows its own label on the same line. A number that happens to
    appear somewhere in the page is not an accounting fact, so there is no whole-line fallback.
    """
    found: dict[str, list[tuple[str, str]]] = {name: [] for name in SUPPORTED_FIELDS}

    for raw_line in text.splitlines() or [text]:
        line = raw_line.strip()
        if not line:
            continue

        tail = _after((r"\binvoice\b\s*(?:no\.?|number|#)", r"\binv\b\s*[:#]"), line)
        match = re.search(r"[:#]?\s*([A-Za-z0-9][\w\-/]*)", tail) if tail else None
        if match and any(char.isdigit() for char in match.group(1)):
            found["supplier_invoice_number"].append((match.group(1), line))

        for field_name in ("invoice_date", "due_date"):
            tail = _after(_LABELS[field_name], line)
            match = _DATE.search(tail) if tail else None
            if match:
                found[field_name].append((match.group(0), line))

        for token in _CURRENCY.findall(line):
            if token in KNOWN_CURRENCIES:
                found["currency"].append((token, line))
                break

        tail = _after(_LABELS["supplier_ref"], line)
        match = re.search(r"[:#-]?\s*([A-Za-z0-9][\w\-/]{0,40})", tail) if tail else None
        if match:
            found["supplier_ref"].append((match.group(1), line))

        tail = _after(_LABELS["purchase_order_ref"], line)
        match = re.search(r"[:#]?\s*([A-Za-z0-9][\w\-/]{0,40})", tail) if tail else None
        if match and any(char.isdigit() for char in match.group(1)):
            found["purchase_order_ref"].append((match.group(1), line))

        candidate = _total_candidate(line)
        if candidate is not None:
            field_name, amount = candidate
            found[field_name].append((amount, line))
    return found

def _split_row(line: str) -> list[str]:
    if "|" in line:
        return [cell.strip() for cell in line.split("|")]
    return [cell.strip() for cell in re.split(r"\t+|\s{2,}", line.strip())]


def _column_of(cell: str) -> str | None:
    key = _normalise_text(cell).strip(" :%")
    for name, aliases in LINE_COLUMNS:
        if key in aliases:
            return name
    return None


def _parse_lines(text: str) -> tuple[NormalizedLine, ...]:
    """Read the one supported labelled line-table layout, or refuse.

    A bounded parser with evidence per field is the honest alternative to inferring an allocation
    from a total that happens to match.
    """
    rows = text.splitlines()
    header_index = -1
    columns: dict[str, int] = {}
    for index, raw in enumerate(rows):
        cells = _split_row(raw)
        if len(cells) < len(LINE_COLUMNS):
            continue
        resolved = {_column_of(cell): position for position, cell in enumerate(cells) if _column_of(cell)}
        if len(resolved) == len(LINE_COLUMNS):
            header_index = index
            columns = {name: position for name, position in resolved.items() if name}
            break
    if header_index < 0:
        raise UnsupportedLineData(
            "the document has no line table with labelled "
            + ", ".join(name for name, _aliases in LINE_COLUMNS)
            + " columns, which is the only line layout this reader supports"
        )

    lines: list[NormalizedLine] = []
    for raw in rows[header_index + 1 :]:
        if not raw.strip():
            if lines:
                break
            continue
        cells = _split_row(raw)
        if len(cells) != len(columns):
            if lines:
                break
            raise UnsupportedLineData(
                f"a line row has {len(cells)} cells where the header has {len(columns)}"
            )
        first = _normalise_text(cells[0])
        if first.startswith(("total", "subtotal", "sub-total", "net ", "tax ", "vat ")):
            break
        values = {name: cells[position] for name, position in columns.items()}
        try:
            line = NormalizedLine(
                description=values["description"],
                quantity=_decimal(values["quantity"]),
                unit_price=_decimal(values["unit_price"]),
                net_amount=_decimal(values["net_amount"]),
                tax_rate=_decimal(values["tax_rate"].strip("% ")),
                tax_amount=_decimal(values["tax_amount"]),
                source_excerpt=raw.strip()[:200],
                evidence=tuple(
                    FieldEvidence(
                        field=f"lines[{len(lines)}].{name}",
                        value=str(values[name]),
                        confidence=1.0,
                        corroborated=True,
                        origin="document",
                        source_excerpt=raw.strip()[:200],
                    )
                    for name in (
                        "description",
                        "quantity",
                        "unit_price",
                        "net_amount",
                        "tax_rate",
                        "tax_amount",
                    )
                ),
            )
        except (InvalidOperation, ValueError) as exc:
            raise UnsupportedLineData(f"a line row is not numeric: {raw.strip()[:120]}") from exc
        if not line.description:
            raise UnsupportedLineData(f"a line row has no description: {raw.strip()[:120]}")
        if line.quantity <= 0 or line.net_amount <= 0:
            raise UnsupportedLineData(
                f"a line row has no positive quantity or amount: {raw.strip()[:120]}"
            )
        if (line.quantity * line.unit_price).quantize(Decimal("0.01")) != line.net_amount.quantize(
            Decimal("0.01")
        ):
            raise ExtractionConflict(
                f"line {len(lines) + 1} states a net amount {line.net_amount} that its quantity "
                f"{line.quantity} and unit price {line.unit_price} do not produce"
            )
        expected_tax = (line.net_amount * line.tax_rate / Decimal("100")).quantize(Decimal("0.01"))
        if expected_tax != line.tax_amount.quantize(Decimal("0.01")):
            raise ExtractionConflict(
                f"line {len(lines) + 1} states a tax amount {line.tax_amount} that its rate "
                f"{line.tax_rate}% on {line.net_amount} does not produce"
            )
        lines.append(line)

    if not lines:
        raise UnsupportedLineData("the line table has no line rows, so the invoice has no lines")
    return tuple(lines)


def _decimal(value: str) -> Decimal:
    cleaned = (
        value.replace(",", "") if value.count(",") and "." in value else value.replace(",", ".")
    )
    return Decimal(cleaned.strip())


def normalise_extraction(
    extracted: ExtractedDocument,
    *,
    declared: Mapping[str, str],
    required: tuple[str, ...] = REQUIRED_FIELDS,
    minimum_confidence: float = 1.0,
    expected_sha256: str | None = None,
    process_id: str = "",
    customer_id: str = "",
) -> NormalizedInvoice:
    """Establish the typed values from the document, or refuse and send the invoice to a human."""
    if expected_sha256 and expected_sha256 != extracted.source_sha256:
        raise ExtractionIncomplete(
            "the extracted document hash does not match the document that was received"
        )
    candidates = _candidates(extracted.text)
    evidence: list[FieldEvidence] = []
    values: dict[str, str] = {}
    warnings: list[str] = []
    unestablished: list[str] = []

    for field_name in SUPPORTED_FIELDS:
        claimed = str(declared.get(field_name, "") or "")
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
                    origin="absent",
                    source_excerpt=" | ".join(sorted(distinct))[:200],
                )
            )
            warnings.append(
                f"{field_name} appears with more than one value in the document: "
                + ", ".join(sorted(distinct))
            )
            unestablished.append(field_name)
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
        # The document states nothing for this field. A claim is not a substitute: it stops the
        # process for review instead of being promoted into an accounting fact.
        evidence.append(
            FieldEvidence(
                field=field_name,
                value=claimed,
                confidence=0.0,
                corroborated=False,
                origin="absent",
                source_excerpt="",
            )
        )
        if field_name in OPTIONAL_FIELDS and not claimed:
            warnings.append(f"{field_name} is not stated by the document and nothing was claimed")
            continue
        unestablished.append(field_name)
        warnings.append(
            f"{field_name} was not established by the document"
            + (" and the request claimed a value the document does not support" if claimed else "")
        )

    lines = _parse_lines(extracted.text)

    normalised = NormalizedInvoice(
        process_id=process_id,
        customer_id=customer_id,
        source_sha256=extracted.source_sha256,
        engine=extracted.engine,
        engine_version=extracted.engine_version,
        supplier_ref=values.get("supplier_ref", ""),
        supplier_invoice_number=values.get("supplier_invoice_number", ""),
        invoice_date=_iso_date(values.get("invoice_date", "")),
        due_date=_iso_date(values.get("due_date", "")),
        purchase_order_ref=values.get("purchase_order_ref", ""),
        currency=values.get("currency", "").upper(),
        net_total=_to_decimal(values.get("net_total", "")),
        tax_total=_to_decimal(values.get("tax_total", "")),
        grand_total=_to_decimal(values.get("grand_total", "")),
        lines=lines,
        fields=tuple(evidence),
        warnings=tuple(warnings),
    )
    _check_totals_against_lines(normalised)

    missing_required = [name for name in required if name in unestablished]
    # An optional field the request claims is not optional: the claim has to be established by the
    # document or corrected by a human, or the process stops for review.
    claimed_unestablished = [
        name for name in unestablished if str(declared.get(name, "") or "").strip()
    ]
    required_confidence = min(
        (field.confidence for field in normalised.fields if field.field in required),
        default=0.0,
    )
    if missing_required or claimed_unestablished or required_confidence < minimum_confidence:
        raise ExtractionIncomplete(
            "required fields not established: "
            + ", ".join(missing_required or claimed_unestablished or list(normalised.missing))
        )
    return normalised


def _check_totals_against_lines(normalised: NormalizedInvoice) -> None:
    """The stated totals must be the sums of the stated lines, or the document is not readable."""
    net = sum((line.net_amount for line in normalised.lines), Decimal("0"))
    tax = sum((line.tax_amount for line in normalised.lines), Decimal("0"))
    if net.quantize(Decimal("0.01")) != normalised.net_total.quantize(Decimal("0.01")):
        raise ExtractionConflict(
            f"the document's net total {normalised.net_total} is not the sum of its line amounts "
            f"{net}"
        )
    if tax.quantize(Decimal("0.01")) != normalised.tax_total.quantize(Decimal("0.01")):
        raise ExtractionConflict(
            f"the document's tax total {normalised.tax_total} is not the sum of its line tax "
            f"amounts {tax}"
        )
    if (normalised.net_total + normalised.tax_total).quantize(Decimal("0.01")) != (
        normalised.grand_total.quantize(Decimal("0.01"))
    ):
        raise ExtractionConflict(
            "the document's net, tax and grand totals are not internally consistent"
        )


def apply_human_correction(
    normalised: NormalizedInvoice,
    *,
    field: str,
    value: str,
    claims: PrincipalClaims,
    reason: str,
    customer_id: str,
    site: str,
    process_id: str,
    authorization: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> NormalizedInvoice:
    """Record an attributable human correction of one field.

    A correction is the only way a value the document did not support can reach an approval. It is
    bound to a principal that a trusted verifier authenticated, and to the exact customer, Site,
    process and source document it corrects, so it cannot be replayed onto another invoice.

    There is no identity provider in this deployment, so there is no production surface that calls
    this: `UnavailableIdentityVerifier` refuses every assertion and the correction operation stays
    unavailable rather than exposed unauthenticated.
    """
    if claims.kind is not ActorKind.HUMAN_APPROVER:
        raise ExtractionIncomplete(f"{claims.kind.value} may not correct an extraction")
    if Permission.CORRECT_EXTRACTION not in claims.permissions:
        raise ExtractionIncomplete(
            f"{claims.principal_id} does not hold the extraction-correction permission"
        )
    if not claims.principal_id or not claims.method:
        raise ExtractionIncomplete(
            "a correction requires a principal authenticated by a verifier, not a supplied name"
        )
    if claims.authenticated_at is None:
        raise ExtractionIncomplete("a correction requires an authenticated session")
    if not reason:
        raise ExtractionIncomplete("a correction requires a reason")
    if field not in SUPPORTED_FIELDS:
        raise ExtractionIncomplete(f"{field} is not a correctable field")
    if not normalised.source_sha256:
        raise ExtractionIncomplete("a correction must bind to the source document's SHA-256")
    if customer_id != normalised.customer_id or process_id != normalised.process_id:
        raise ExtractionIncomplete(
            "the correction belongs to a different customer or process than the record it corrects"
        )
    if not site:
        raise ExtractionIncomplete("a correction must bind to the Site it was made for")

    previous = str(getattr(normalised, field) or "")
    corrected = _correction(
        field=field,
        previous=previous,
        value=value,
        claims=claims,
        reason=reason,
        customer_id=customer_id,
        site=site,
        process_id=process_id,
        document_sha256=normalised.source_sha256,
        authorization=authorization or {},
        now=now or utcnow(),
    )

    updated: list[FieldEvidence] = []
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
                origin=f"human:{claims.principal_id}",
                source_excerpt=f"{reason} (corrected by {claims.principal_id})"[:200],
            )
        )
    if not seen:
        updated.append(
            FieldEvidence(
                field=field,
                value=value,
                confidence=1.0,
                corroborated=True,
                origin=f"human:{claims.principal_id}",
                source_excerpt=f"{reason} (corrected by {claims.principal_id})"[:200],
            )
        )

    overrides: dict[str, Any] = {}
    if field in ("supplier_ref", "supplier_invoice_number", "currency", "purchase_order_ref"):
        overrides[field] = value
    elif field in ("invoice_date", "due_date"):
        overrides[field] = _iso_date(value)
    else:
        overrides[field] = _to_decimal(value)
    return normalised.model_copy(
        update={
            "fields": tuple(updated),
            "corrections": (*normalised.corrections, corrected),
            **overrides,
        }
    )


def _correction(
    *,
    field: str,
    previous: str,
    value: str,
    claims: PrincipalClaims,
    reason: str,
    customer_id: str,
    site: str,
    process_id: str,
    document_sha256: str,
    authorization: Mapping[str, str],
    now: datetime,
) -> HumanCorrection:
    context = dict(claims.authorization_metadata())
    context.update({str(key): str(item) for key, item in authorization.items()})
    context["customer_id"] = customer_id
    context["site"] = site
    context["process_id"] = process_id
    context["document_sha256"] = document_sha256
    return HumanCorrection(
        field=field,
        previous_value=previous,
        new_value=value,
        principal_id=claims.principal_id,
        principal_method=claims.method,
        customer_id=customer_id,
        site=site,
        process_id=process_id,
        document_sha256=document_sha256,
        reason=reason,
        corrected_at=now.isoformat(),
        authorization=context,
    )


def _same_value(field: str, found: str, claimed: str) -> bool:
    if field in ("net_total", "tax_total", "grand_total"):
        try:
            return _decimal(found) == _decimal(claimed)
        except (InvalidOperation, ValueError):
            return False
    if field in ("invoice_date", "due_date"):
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
    if not value:
        raise ExtractionIncomplete("an amount the document does not state cannot be assumed to be 0")
    try:
        return _decimal(value)
    except (InvalidOperation, ValueError):
        raise ExtractionIncomplete(f"{value!r} is not an amount") from None


__all__ = [
    "ExtractionAmbiguous",
    "ExtractionConflict",
    "ExtractionIncomplete",
    "FieldEvidence",
    "HumanCorrection",
    "LINE_COLUMNS",
    "NormalizedInvoice",
    "NormalizedLine",
    "OPTIONAL_FIELDS",
    "REQUIRED_FIELDS",
    "SUPPORTED_FIELDS",
    "UnsupportedLineData",
    "apply_human_correction",
    "normalise_extraction",
]
