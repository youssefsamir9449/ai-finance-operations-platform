"""ERPNext over its REST API.

Posting is only ever confirmed by reading the document back and checking its GL entries. The
submit response alone is not evidence that an accounting effect happened.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from pydantic import SecretStr

from finance_platform.domain.finance_processes.ap_invoice import (
    PostingVerification,
    SupplierInvoicePayload,
)
from finance_platform.integrations.base import (
    HttpAdapter,
    VerificationError,
    json_body,
)
from finance_platform.logging import get_logger

log = get_logger("finance_platform.integrations.erpnext")

TOLERANCE = Decimal("0.01")


def _secret(value: SecretStr | str) -> str:
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def _dec(value: Any) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    return Decimal(str(value))


def _json(value: Any) -> str:
    return json.dumps(value)


@dataclass(frozen=True)
class DraftResult:
    document: Mapping[str, Any]
    created: bool


class ErpNextClient(HttpAdapter):
    service = "erpnext"

    def __init__(
        self,
        base_url: str,
        *,
        api_key: SecretStr | str,
        api_secret: SecretStr | str,
        timeout: float = 20.0,
        api_version: str = "v2",
        **kw: Any,
    ) -> None:
        super().__init__(base_url, timeout=timeout, **kw)
        self._api_key = _secret(api_key)
        self._api_secret = _secret(api_secret)
        if api_version not in ("v1", "v2"):
            raise ValueError("api_version must be 'v1' or 'v2'")
        self._api_version = api_version

    def _default_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"token {self._api_key}:{self._api_secret}",
        }

    # -- reads -----------------------------------------------------------
    def get_document(self, doctype: str, name: str) -> dict[str, Any]:
        path = f"/api/resource/{quote(doctype)}/{quote(name, safe='')}"
        response = self.request("GET", path, idempotent=True, operation=f"get {doctype}")
        return json_body(response, service=self.service, operation="get_document")["data"]

    def find_documents(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"filters": _json(filters), "limit_page_length": limit}
        if fields:
            params["fields"] = _json(list(fields))
        path = f"/api/resource/{quote(doctype)}"
        response = self.request(
            "GET", path, params=params, idempotent=True, operation=f"list {doctype}"
        )
        return json_body(response, service=self.service, operation="find_documents")["data"]

    # -- writes ----------------------------------------------------------
    def create_document(self, doctype: str, document: Mapping[str, Any]) -> dict[str, Any]:
        path = f"/api/resource/{quote(doctype)}"
        response = self.request(
            "POST", path, json=dict(document), operation=f"create {doctype}"
        )
        return json_body(response, service=self.service, operation="create_document")["data"]

    def update_document(
        self, doctype: str, name: str, document: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = f"/api/resource/{quote(doctype)}/{quote(name, safe='')}"
        response = self.request(
            "PUT", path, json=dict(document), operation=f"update {doctype}"
        )
        return json_body(response, service=self.service, operation="update_document")["data"]

    def submit_document(self, doctype: str, name: str) -> dict[str, Any]:
        """Submit the document the Site already holds.

        Two paths, chosen by configuration, because they are not equivalent upstream:

        * ``api_version="v2"`` (default): ``POST /api/v2/document/<doctype>/<name>/method/submit``.
          This is the route the framework's own deprecation notice points at.
        * ``api_version="v1"``: ``POST /api/method/frappe.client.submit`` with the document body.
          Frappe marks this RPC deprecated from 2026-12-03 and removes it in v18, so it is a
          compatibility path for Sites that do not expose v2, not the default.

        Neither path is trusted for the posting claim: the caller verifies by read-back.
        """
        if self._api_version == "v2":
            path = f"/api/v2/document/{quote(doctype)}/{quote(name, safe='')}/method/submit"
            response = self.request("POST", path, json={}, operation=f"submit {doctype}")
        else:
            document = self.get_document(doctype, name)
            response = self.request(
                "POST",
                "/api/method/frappe.client.submit",
                json={"doc": document},
                operation=f"submit {doctype}",
            )
        body = json_body(response, service=self.service, operation="submit_document")
        if isinstance(body, dict):
            return body.get("message") or body.get("data") or {}
        return {}

    def gl_entries(self, voucher_no: str) -> list[dict[str, Any]]:
        return self.find_documents(
            "GL Entry",
            [["voucher_no", "=", voucher_no]],
            fields=["name", "account", "debit", "credit", "is_cancelled"],
            limit=200,
        )

    # -- idempotent draft creation ---------------------------------------
    def ensure_draft(
        self,
        doctype: str,
        document: Mapping[str, Any],
        *,
        match_filters: Sequence[Sequence[Any]],
    ) -> DraftResult:
        """Return an existing draft matching the business identity, or create one.

        ERPNext has no idempotency header, so the platform checks before it writes. The residual
        race is documented in docs/integrations/erpnext.md and mitigated by one workflow instance
        per supplier invoice.
        """
        existing = self.find_documents(doctype, match_filters, limit=5)
        drafts = [row for row in existing if int(row.get("docstatus", 0)) == 0]
        if drafts:
            name = str(drafts[0]["name"])
            log.info("reusing existing draft", extra={"doctype": doctype, "document": name})
            return DraftResult(document=self.get_document(doctype, name), created=False)
        return DraftResult(document=self.create_document(doctype, document), created=True)

    # -- verification ----------------------------------------------------
    def verify_posted(
        self,
        doctype: str,
        name: str,
        expected: SupplierInvoicePayload,
    ) -> PostingVerification:
        """Confirm the accounting effect, not just the response."""
        document = self.get_document(doctype, name)
        docstatus = int(document.get("docstatus", 0))
        if docstatus != 1:
            return PostingVerification(
                verified=False,
                doctype=doctype,
                document_name=name,
                docstatus=docstatus,
                gl_entry_count=0,
                detail="document is not submitted",
            )

        mismatches: list[str] = []
        if _dec(document.get("grand_total")) != _dec(expected.grand_total):
            mismatches.append(
                f"grand_total {document.get('grand_total')} != {expected.grand_total}"
            )
        if str(document.get("currency", "")).upper() != expected.currency.upper():
            mismatches.append(f"currency {document.get('currency')} != {expected.currency}")
        if str(document.get("supplier", "")) != expected.supplier_ref:
            mismatches.append(
                f"supplier {document.get('supplier')} != {expected.supplier_ref}"
            )
        if mismatches:
            return PostingVerification(
                verified=False,
                doctype=doctype,
                document_name=name,
                docstatus=docstatus,
                gl_entry_count=0,
                detail="; ".join(mismatches),
            )

        entries = [row for row in self.gl_entries(name) if not row.get("is_cancelled")]
        debit = sum((_dec(row.get("debit")) for row in entries), Decimal("0"))
        credit = sum((_dec(row.get("credit")) for row in entries), Decimal("0"))
        if not entries:
            return PostingVerification(
                verified=False,
                doctype=doctype,
                document_name=name,
                docstatus=docstatus,
                gl_entry_count=0,
                detail="no GL entries reference this document",
            )
        if abs(debit - credit) > TOLERANCE:
            return PostingVerification(
                verified=False,
                doctype=doctype,
                document_name=name,
                docstatus=docstatus,
                gl_entry_count=len(entries),
                detail=f"GL entries do not balance: debit {debit}, credit {credit}",
            )
        return PostingVerification(
            verified=True,
            doctype=doctype,
            document_name=name,
            docstatus=docstatus,
            gl_entry_count=len(entries),
            detail=f"submitted with {len(entries)} balanced GL entries",
        )

    def require_posted(
        self, doctype: str, name: str, expected: SupplierInvoicePayload
    ) -> PostingVerification:
        verification = self.verify_posted(doctype, name, expected)
        if not verification.verified:
            raise VerificationError(verification.detail)
        return verification
