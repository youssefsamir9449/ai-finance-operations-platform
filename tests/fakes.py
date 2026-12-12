"""Test doubles.

The ERPNext fake is an in-memory Site that speaks the same HTTP shapes the adapter sends, so the
adapter code itself is exercised rather than bypassed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import unquote

import httpx

from finance_platform.domain.finance_processes.ap_invoice import (
    AgentAnalysis,
    ExtractedDocument,
)
from finance_platform.integrations.euron.client import AgentRun


#: A document in the one labelled layout the extraction reader supports: header fields, a line
#: table with every column labelled, and totals that its own lines produce.
SUPPLIER_INVOICE_TEXT = (
    "Supplier: SUP-1\n"
    "Invoice Number: INV-1\n"
    "Invoice Date: 2026-12-01\n"
    "Currency: USD\n"
    "Description | Qty | Unit price | Net amount | Tax rate | Tax amount\n"
    "Consulting hours | 10 | 10.00 | 100.00 | 14 | 14.00\n"
    "Net total 100.00\n"
    "Tax 14.00\n"
    "Total 114.00\n"
)


class FakeExtractor:
    def __init__(self, text: str = SUPPLIER_INVOICE_TEXT) -> None:
        self.text = text
        self.calls: list[str] = []

    def convert(self, data: bytes, *, filename: str) -> ExtractedDocument:
        import hashlib

        self.calls.append(filename)
        return ExtractedDocument(
            source_sha256=hashlib.sha256(data).hexdigest(),
            filename=filename,
            text=self.text,
            page_count=1,
            engine="docling",
            engine_version="test",
        )


class FakeEuron:
    """Returns a fixed structured analysis. No network."""

    def __init__(self, output: dict[str, Any] | None = None, status: str = "completed") -> None:
        self.output = output or {
            "narrative": "Two lines, tax consistent, no anomalies found.",
            "findings": [{"kind": "note", "detail": "supplier invoice layout is standard"}],
            "open_questions": [],
        }
        self.status = status
        self.calls: list[dict[str, Any]] = []

    def start_agent_run(
        self,
        agent_id: str,
        *,
        task: str,
        idempotency_key: str,
        input_payload: dict[str, Any] | None = None,
        wait_seconds: int = 0,
    ) -> AgentRun:
        self.calls.append(
            {
                "agent_id": agent_id,
                "task": task,
                "idempotency_key": idempotency_key,
                "input": input_payload,
            }
        )
        return AgentRun(run_id=f"run-{len(self.calls)}", status=self.status, output=self.output)


def precision_message(
    company: str, currency: str, fieldname: str = "debit", **overrides: Any
) -> dict[str, Any]:
    """The Site-side precision method's response, shaped as the platform's contract requires."""
    message: dict[str, Any] = {
        "company": company,
        "currency": currency,
        "field": {
            "doctype": "GL Entry",
            "fieldname": fieldname,
            "fieldtype": "Currency",
            "options": "Company:company:default_currency",
            "precision": None,
        },
        "global_currency_precision": {"configured": False, "value": None},
        "global_number_format": "#,###.##",
        "use_number_format_from_currency": True,
        "currency_number_format": "",
        "effective_precision": 2,
        "effective_number_format": "#,###.##",
        "smallest_currency_fraction_value": "0.01",
        "source": "frappe.model.meta.get_field_precision",
    }
    message.update(overrides)
    return message


@dataclass
class FakeErpNextSite:
    """A stateful in-memory ERPNext Site behind an httpx transport."""

    company: str = "Acme Trading LLC"
    currency: str = "USD"
    documents: dict[str, dict[str, Any]] = field(default_factory=dict)
    gl_entries: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    requests: list[tuple[str, str]] = field(default_factory=list)
    submit_fails: bool = False
    skip_gl_entries: bool = False
    lose_response_after_submit: bool = False
    read_fails: bool = False
    omit_company_on_reads: bool = False
    query_requests: list[dict[str, str]] = field(default_factory=list)
    submit_calls: int = 0
    #: The Site-side precision method's answer. `precision_overrides` patches the default message;
    #: `precision_response` replaces it entirely, for malformed-response cases.
    precision_overrides: dict[str, Any] = field(default_factory=dict)
    #: Per-field overrides, keyed by "debit"/"credit", applied after the shared ones.
    precision_field_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    precision_response: dict[str, Any] | None = None
    precision_status: int = 200
    precision_requests: list[dict[str, str]] = field(default_factory=list)
    #: The complete-match Site extension is optional and disabled/failing modes are explicit.
    match_lookup_enabled: bool = True
    match_lookup_disabled: bool = False
    match_lookup_status: int = 200
    match_lookup_response: dict[str, Any] | None = None
    match_lookup_page_cap: int | None = None
    match_requests: list[dict[str, str]] = field(default_factory=list)
    #: The atomic ensure capability. The default Site implements it the way the app does: one
    #: transaction that creates the invoice or returns the one that already owns the identity.
    ensure_enabled: bool = True
    ensure_status: int = 200
    ensure_response: dict[str, Any] | None = None
    ensure_requests: list[dict[str, Any]] = field(default_factory=list)
    capability_enabled: bool = True
    capability_response: dict[str, Any] | None = None
    #: A reservation this Site's ensure endpoint already holds, as (name, docstatus), for the case
    #: where another actor won the identity between the platform's pre-read and its write.
    ensure_winner: tuple[str, int] | None = None
    #: Normal List visibility can hide stored invoices through user or custom query permissions.
    permission_hidden_invoice_names: set[str] = field(default_factory=set)
    permission_query_hidden_invoice_names: set[str] = field(default_factory=set)
    #: Optional server-side list page caps, used to model real Sites with smaller limits.
    purchase_invoice_page_cap: int | None = None
    gl_page_cap: int | None = None
    gl_requests: list[dict[str, Any]] = field(default_factory=list)
    gl_counts: list[int] = field(default_factory=list)
    gl_count_override: int | None = None
    gl_count_sequence: list[int] = field(default_factory=list)
    _counter: int = 0

    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url="https://erp.example.test",
            transport=httpx.MockTransport(self.handle),
            timeout=5.0,
        )

    # -- routing ---------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        method = request.method
        self.requests.append((method, path))
        self.query_requests.append(dict(request.url.params))
        body = json.loads(request.content or b"{}") if request.content else {}

        if path == "/api/method/finance_platform.api.find_purchase_invoice_matches" and method == "GET":
            params = dict(request.url.params)
            self.match_requests.append(params)
            if not self.match_lookup_enabled:
                return httpx.Response(404, json={"exc_type": "NotFound"})
            if self.match_lookup_disabled:
                return httpx.Response(403, json={"exc_type": "PermissionError", "exception": "capability disabled"})
            if self.match_lookup_status != 200:
                return httpx.Response(
                    self.match_lookup_status,
                    json={"exc_type": "PermissionError" if self.match_lookup_status == 403 else "ServiceUnavailable"},
                )
            if self.match_lookup_response is not None:
                return httpx.Response(200, json=self.match_lookup_response)
            matches: list[dict[str, Any]] = []
            for name, stored in self.documents.items():
                if (
                    stored.get("bill_no") == params.get("bill_no")
                    and stored.get("supplier") == params.get("supplier")
                    and stored.get("company", self.company) == params.get("company")
                ):
                    matches.append({
                        "doctype": stored.get("doctype", "Purchase Invoice"),
                        "name": stored.get("name", name),
                        "company": stored.get("company", self.company),
                        "docstatus": stored.get("docstatus"),
                    })
            exact_count = len(matches)
            row_limit = self.match_lookup_page_cap if self.match_lookup_page_cap is not None else 3
            matches = matches[:row_limit]
            overflow = exact_count > 2
            matches = matches[:2]
            complete = not overflow and exact_count == len(matches)
            message = {
                "contract": "finance-platform.purchase-invoice-match.v2",
                "authorized": True,
                "company": params.get("company"),
                "identity": {"bill_no": params.get("bill_no"), "supplier": params.get("supplier")},
                "complete": complete,
                "overflow": overflow,
                "match_count": None if overflow else exact_count,
                "match_count_lower_bound": 3 if overflow else None,
                "matches": matches,
            }
            return httpx.Response(200, json={"message": message})
        if path == "/api/method/finance_platform.api.ensure_purchase_invoice_draft" and method == "POST":
            self.ensure_requests.append(body)
            if not self.ensure_enabled:
                return httpx.Response(404, json={"exc_type": "NotFound"})
            if self.ensure_status != 200:
                return httpx.Response(self.ensure_status, json={"exc_type": "ValidationError"})
            if self.ensure_response is not None:
                return httpx.Response(200, json=self.ensure_response)
            company = body.get("company")
            bill_no = body.get("bill_no")
            supplier = body.get("supplier")
            if company != self.company:
                return httpx.Response(
                    403, json={"exc_type": "PermissionError", "exception": "Company is not allowlisted"}
                )
            if self.ensure_winner is not None:
                name, docstatus = self.ensure_winner
                if docstatus != 0:
                    return httpx.Response(
                        417,
                        json={
                            "exc_type": "ValidationError",
                            "exception": f"Purchase Invoice {name} owns this identity and is not a Draft",
                        },
                    )
                return httpx.Response(200, json={"message": self._ensure_message("existing", name, docstatus, body)})
            for name, stored in self.documents.items():
                if (
                    stored.get("bill_no") == bill_no
                    and stored.get("supplier") == supplier
                    and stored.get("company", self.company) == company
                ):
                    if stored.get("docstatus") != 0:
                        return httpx.Response(
                            417,
                            json={
                                "exc_type": "ValidationError",
                                "exception": f"Purchase Invoice {name} owns this identity and is not a Draft",
                            },
                        )
                    return httpx.Response(
                        200, json={"message": self._ensure_message("existing", name, stored.get("docstatus"), body)}
                    )
            created = self._create(dict(body.get("document") or {}))
            document = json.loads(created.content)["data"]
            return httpx.Response(
                200, json={"message": self._ensure_message("created", document["name"], 0, body)}
            )
        if path == "/api/method/finance_platform.api.purchase_invoice_identity_capability" and method == "GET":
            if not self.capability_enabled:
                return httpx.Response(404, json={"exc_type": "NotFound"})
            if self.capability_response is not None:
                return httpx.Response(200, json={"message": self.capability_response})
            return httpx.Response(200, json={"message": self._capability_message()})
        if path == "/api/resource/Purchase Invoice" and method == "POST":
            return self._create(body)
        if path.startswith("/api/resource/Purchase Invoice/"):
            if self.read_fails:
                return httpx.Response(503, text="unavailable")
            name = path.rsplit("/", 1)[-1]
            if name not in self.documents:
                return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
            if method == "PUT":
                self.documents[name].update(body)
                document = dict(self.documents[name])
                document.setdefault("name", name)
                document.setdefault("doctype", "Purchase Invoice")
                document.setdefault("company", self.company)
                return httpx.Response(200, json={"data": document})
            document = dict(self.documents[name])
            document.setdefault("name", name)
            document.setdefault("doctype", "Purchase Invoice")
            document.setdefault("company", self.company)
            if self.omit_company_on_reads:
                document.pop("company", None)
            return httpx.Response(200, json={"data": document})
        if path == "/api/resource/Purchase Invoice" and method == "GET":
            filters = json.loads(request.url.params.get("filters", "[]"))
            raw_fields = request.url.params.get("fields")
            # Frappe get_list defaults to the name column only. Do not make a list result
            # look like a full document or invent Company/docstatus values for a stored row.
            fields = json.loads(raw_fields) if raw_fields else ["name"]
            limit = int(request.url.params.get("limit_page_length", 20))
            start_at = int(request.url.params.get("limit_start", 0))
            if self.purchase_invoice_page_cap is not None:
                limit = min(limit, self.purchase_invoice_page_cap)
            matching = []
            for name, stored in self.documents.items():
                if name in self.permission_hidden_invoice_names or name in self.permission_query_hidden_invoice_names:
                    continue
                document = dict(stored)
                document.setdefault("name", name)
                if self.omit_company_on_reads:
                    document.pop("company", None)
                if self._matches(document, filters):
                    matching.append(document)
            page = matching[start_at : start_at + limit]
            if "*" in fields:
                rows = page
            else:
                rows = [
                    {field: document[field] for field in fields if field in document}
                    for document in page
                ]
            return httpx.Response(200, json={"data": rows})
        if path == "/api/method/finance_platform.api.get_company_gl_precision":
            self.precision_requests.append(dict(request.url.params))
            if self.precision_status != 200:
                return httpx.Response(self.precision_status, json={"exc_type": "PermissionError"})
            if self.precision_response is not None:
                return httpx.Response(200, json={"message": self.precision_response})
            field_name = request.url.params.get("field", "debit")
            message = precision_message(
                request.url.params.get("company", ""),
                request.url.params.get("currency", ""),
                field_name,
            )
            message.update(self.precision_overrides)
            message.update(self.precision_field_overrides.get(field_name, {}))
            return httpx.Response(200, json={"message": message})
        if path.startswith("/api/v2/doctype/") and path.endswith("/count"):
            doctype = path[len("/api/v2/doctype/") : -len("/count")]
            filters = json.loads(request.url.params.get("filters", "[]"))
            if doctype != "GL Entry":
                return httpx.Response(404, json={"exc_type": "NotFound"})
            count = len(self._matching_gl_rows(filters))
            if self.gl_count_sequence:
                count = self.gl_count_sequence.pop(0)
            elif self.gl_count_override is not None:
                count = self.gl_count_override
            self.gl_counts.append(count)
            return httpx.Response(200, json={"data": count})
        if path == "/api/resource/GL Entry":
            filters = json.loads(request.url.params.get("filters", "[]"))
            raw_fields = request.url.params.get("fields")
            fields = json.loads(raw_fields) if raw_fields else ["name"]
            limit = int(request.url.params.get("limit_page_length", 20))
            start_at = int(request.url.params.get("limit_start", 0))
            if self.gl_page_cap is not None:
                limit = min(limit, self.gl_page_cap)
            self.gl_requests.append(
                {"filters": filters, "fields": fields, "limit": limit, "start": start_at}
            )
            page = self._matching_gl_rows(filters)[start_at : start_at + limit]
            if "*" in fields:
                page = [dict(row) for row in page]
            else:
                # Match Frappe's projection: only asked-for fields that the stored row actually has.
                page = [{field: row[field] for field in fields if field in row} for row in page]
            return httpx.Response(200, json={"data": page})
        if path.startswith("/api/v2/document/") and path.endswith("/method/submit"):
            parts = path.split("/")
            name = parts[5] if len(parts) > 5 else ""
            return self._submit(name)
        if path == "/api/method/frappe.client.submit":
            if self.submit_fails:
                return httpx.Response(500, json={"exc_type": "TimeoutError"})
            doc = body.get("doc", {})
            return self._submit(doc.get("name", ""))
        return httpx.Response(404, json={"exc_type": "NotFound", "path": path})

    def _matching_gl_rows(self, filters: list[list[Any]]) -> list[dict[str, Any]]:
        """Every row that matches all supplied filters, whichever voucher it belongs to."""
        rows: list[dict[str, Any]] = []
        for entries in self.gl_entries.values():
            for row in entries:
                if self._matches(row, filters):
                    rows.append(row)
        return rows

    def _submit(self, name: str) -> httpx.Response:
        self.submit_calls += 1
        if self.submit_fails:
            return httpx.Response(500, json={"exc_type": "TimeoutError"})
        if name not in self.documents:
            return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
        if self.documents[name].get("docstatus") == 2:
            return httpx.Response(
                417,
                json={
                    "exc_type": "ValidationError",
                    "_server_messages": '["{\"message\": \"Document is cancelled\"}"]',
                },
            )
        self.documents[name]["docstatus"] = 1
        if not self.skip_gl_entries:
            self.gl_entries[name] = _gl_entries(self.documents[name])
        if self.lose_response_after_submit:
            # the document was submitted, but the client never sees the response
            raise httpx.ReadTimeout("response lost", request=None)  # type: ignore[arg-type]
        return httpx.Response(200, json={"message": self.documents[name]})

    def _ensure_message(self, outcome: str, name: str, docstatus: Any, body: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "contract": "finance-platform.purchase-invoice-ensure.v1",
            "outcome": outcome,
            "authorized": True,
            "authorized_as": "finplat-integration@example.test",
            "authorized_role": "Finance Purchase Invoice Creator",
            "company": body.get("company"),
            "identity": {"bill_no": body.get("bill_no"), "supplier": body.get("supplier")},
            "doctype": "Purchase Invoice",
            "name": name,
            "docstatus": docstatus,
        }

    def _capability_message(self) -> dict[str, Any]:
        return {
            "contract": "finance-platform.purchase-invoice-identity-capability.v3",
            "match_contract": "finance-platform.purchase-invoice-match.v2",
            "ensure_contract": "finance-platform.purchase-invoice-ensure.v1",
            "identity_doctype": "Finance Platform Purchase Invoice Identity",
            "uniqueness": "database primary key of the identity DocType",
            "database": "mariadb",
            "database_version": "10.11.8-MariaDB",
            "transaction_isolation": "REPEATABLE-READ",
            "innodb_snapshot_isolation": "OFF",
            "frappe_version": "15.130.1",
            "doctype_installed": True,
            "schema_columns": [
                "name", "reservation_key", "identity_tuple", "company",
                "bill_no", "supplier", "purchase_invoice",
            ],
            "identity_primary_key": ["name"],
            "identity_autoname": "field:reservation_key",
            "identity_unique_field": "reservation_key",
            "schema_verified": True,
            "backfill_patch": "finance_platform_erpnext.patches.v1_0.backfill_purchase_invoice_identities",
            "backfill_completed": True,
            "backfill_coverage_verified": True,
            "backfill_invoice_count": 0,
            "backfill_reservation_count": 0,
            "runtime_hook_expected": "finance_platform_erpnext.identity.reserve_on_validate",
            "runtime_hook_handlers": ["finance_platform_erpnext.identity.reserve_on_validate"],
            "runtime_hook_registered": True,
            "readiness_errors": [],
            "ready": True,
            "authorized_as": "finplat-integration@example.test",
        }

    def _create(self, body: dict[str, Any]) -> httpx.Response:
        self._counter += 1
        name = f"PI-{self._counter:04d}"
        document = dict(body)
        document["name"] = name
        document["docstatus"] = 0
        document.setdefault("doctype", "Purchase Invoice")
        document.setdefault("company", self.company)
        document.setdefault("currency", self.currency)
        document["grand_total"] = _total(document)
        self.documents[name] = document
        return httpx.Response(200, json={"data": document})

    @staticmethod
    def _matches(document: dict[str, Any], filters: list[list[Any]]) -> bool:
        for _field_, _op, value in filters:
            if str(document.get(_field_)) != str(value):
                return False
        return True


def _gl_entries(document: dict[str, Any]) -> list[dict[str, Any]]:
    """ERPNext-shaped GL entries: payable credit, item debits, tax debits.

    Every field the platform's GL contract requests is present, because a real Site returns the
    columns it was asked for and the platform refuses a row that arrives without them.
    """
    rate = Decimal(str(document.get("conversion_rate") or 1))
    name = document.get("name", "")
    company = document.get("company", "")
    currency = document.get("currency", "")
    posting_date = document.get("posting_date", "")
    counter = {"n": 0}

    def money(value: Any) -> float:
        return float(Decimal(str(value)).quantize(Decimal("0.01")))

    def row(account: str, side: str, amount: Any, **extra: Any) -> dict[str, Any]:
        counter["n"] += 1
        base = Decimal(str(amount)) * rate
        entry = {
            "name": f"gle-{name}-{counter['n']:04d}",
            "voucher_type": "Purchase Invoice",
            "voucher_no": name,
            "company": company,
            "posting_date": posting_date,
            "account": account,
            "account_currency": currency,
            "debit": money(base) if side == "debit" else 0.0,
            "credit": money(base) if side == "credit" else 0.0,
            "debit_in_account_currency": money(amount) if side == "debit" else 0.0,
            "credit_in_account_currency": money(amount) if side == "credit" else 0.0,
            "debit_in_transaction_currency": money(amount) if side == "debit" else 0.0,
            "credit_in_transaction_currency": money(amount) if side == "credit" else 0.0,
            "transaction_currency": currency,
            "transaction_exchange_rate": float(rate),
            "party_type": "",
            "party": "",
            "cost_center": "",
            "project": "",
            "against": "",
            "against_voucher": name,
            "against_voucher_type": "Purchase Invoice",
            "due_date": document.get("due_date", ""),
            "is_cancelled": 0,
            "is_opening": "No",
        }
        entry.update(extra)
        return entry

    entries = [
        row(
            document.get("credit_to") or "Creditors - ATL",
            "credit",
            document.get("grand_total", 0),
            party_type="Supplier",
            party=document.get("supplier", ""),
            cost_center=document.get("cost_center", ""),
            project=document.get("project", ""),
        )
    ]
    for item in document.get("items", []) or []:
        entries.append(
            row(
                item.get("expense_account", ""),
                "debit",
                item.get("amount", 0),
                cost_center=item.get("cost_center", ""),
                project=item.get("project") or document.get("project", ""),
            )
        )
    for tax in document.get("taxes", []) or []:
        entries.append(
            row(
                tax.get("account_head", ""),
                "debit" if str(tax.get("add_deduct_tax", "Add")) == "Add" else "credit",
                tax.get("tax_amount", 0),
                cost_center=tax.get("cost_center", ""),
            )
        )
    return entries


def _total(document: dict[str, Any]) -> float:
    net = Decimal("0")
    for row in document.get("items", []):
        net += Decimal(str(row.get("amount", "0")))
    tax = Decimal("0")
    for row in document.get("taxes", []) or []:
        if str(row.get("charge_type")) == "On Net Total":
            tax += net * Decimal(str(row.get("rate", "0"))) / Decimal("100")
    return float(net + tax)


def fixed_analysis() -> AgentAnalysis:
    return AgentAnalysis(narrative="ok", findings=(), open_questions=(), run_id="run-1")
