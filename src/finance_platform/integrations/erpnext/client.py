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
from finance_platform.domain.gl import GL_ENTRY_FIELDS
from finance_platform.domain.precision import (
    NUMBER_FORMAT_SETTING,
    CurrencyPrecision,
    PrecisionUnavailable,
)
from finance_platform.integrations.base import (
    HttpAdapter,
    VerificationError,
    json_body,
)
from finance_platform.logging import get_logger

log = get_logger("finance_platform.integrations.erpnext")

TOLERANCE = Decimal("0.01")

#: How many GL Entry rows are requested per page. Completeness is established by paging until a
#: short page, so a server-side cap on the page length cannot hide a row behind the first page.
GL_PAGE_SIZE = 100
#: Beyond this many entries for one voucher the result is not one document's postings, and the
#: platform refuses rather than verifying a partial view of an implausibly large set.
GL_MAX_ENTRIES = 2000


class GLResultIncomplete(VerificationError):
    """The GL set for a voucher could not be established completely."""


def _secret(value: SecretStr | str) -> str:
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def _dec(value: Any) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    return Decimal(str(value))


_TRUTHY = frozenset({"1", "yes", "true", "y"})


def _flag(value: Any) -> bool:
    """Read a Frappe Check/Select flag. "No" is not set; neither is 0, "" or None."""
    if value is None or isinstance(value, bool):
        return bool(value)
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value)) != 0
    return str(value).strip().lower() in _TRUTHY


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
        limit_start: int = 0,
        order_by: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"filters": _json(filters), "limit_page_length": limit}
        if fields:
            params["fields"] = _json(list(fields))
        if limit_start:
            params["limit_start"] = limit_start
        if order_by:
            params["order_by"] = order_by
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

    def count_documents(
        self, doctype: str, filters: Sequence[Sequence[Any]]
    ) -> int:
        """How many rows the Site says match, so a paged read can prove it read them all."""
        response = self.request(
            "GET",
            "/api/method/frappe.client.get_count",
            params={"doctype": doctype, "filters": _json(filters)},
            idempotent=True,
            operation=f"count {doctype}",
        )
        body = json_body(response, service=self.service, operation="count_documents")
        message = body.get("message")
        if not isinstance(message, int) or isinstance(message, bool) or message < 0:
            raise GLResultIncomplete(
                f"the Site did not report a row count for {doctype}, so completeness of a paged "
                "read cannot be established"
            )
        return message

    def gl_entries(
        self,
        voucher_no: str,
        *,
        page_size: int = GL_PAGE_SIZE,
        max_entries: int = GL_MAX_ENTRIES,
    ) -> list[dict[str, Any]]:
        """Every GL Entry for one voucher, with every field verification needs.

        A single request cannot establish completeness: the Site may cap the page length, and a row
        beyond the first page is invisible without asking for the next one. So the row count is read
        first, the pages are walked in a stable order until that many rows have arrived, duplicates
        across pages are refused, and a set larger than the contract allows is refused rather than
        truncated.
        """
        if not voucher_no:
            raise GLResultIncomplete("no voucher number was supplied, so no GL set can be read")
        filters = [["voucher_no", "=", voucher_no]]
        expected = self.count_documents("GL Entry", filters)
        if expected > max_entries:
            raise GLResultIncomplete(
                f"the Site reports {expected} GL entries for {voucher_no}, beyond the {max_entries} "
                "this contract verifies; the platform cannot verify a set it will not read in full"
            )
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        while len(collected) < expected:
            page = self.find_documents(
                "GL Entry",
                filters,
                fields=list(GL_ENTRY_FIELDS),
                limit=page_size,
                limit_start=len(collected),
                order_by="name asc",
            )
            if not page:
                raise GLResultIncomplete(
                    f"the Site reported {expected} GL entries for {voucher_no} but returned "
                    f"{len(collected)}; the result is incomplete"
                )
            for row in page:
                name = str(row.get("name") or "")
                if not name:
                    raise GLResultIncomplete(
                        "a GL Entry row came back without its name, so the set cannot be "
                        "de-duplicated or proven complete"
                    )
                if name in seen:
                    raise GLResultIncomplete(
                        f"GL Entry {name} came back on more than one page, so the paging is not "
                        "stable and completeness cannot be established"
                    )
                missing = [field for field in GL_ENTRY_FIELDS if field not in row]
                if missing:
                    raise GLResultIncomplete(
                        "the Site returned a GL Entry without fields this contract requested: "
                        + ", ".join(missing)
                    )
                seen.add(name)
                collected.append(row)
        if len(collected) != expected:
            raise GLResultIncomplete(
                f"the Site reported {expected} GL entries for {voucher_no} and {len(collected)} were "
                "read; the result is incomplete"
            )
        return collected

    def currency_precision(self, currency: str) -> CurrencyPrecision:
        """The Company's monetary precision, read from the Site that stores the amounts.

        The pinned framework resolves a Currency field's precision from the Currency's own number
        format, and only when the Site is configured to use it. Neither fact is assumed here: the
        setting is read, the format is mapped through the framework's own table, and anything the
        platform cannot establish is refused.
        """
        code = (currency or "").strip().upper()
        if not code:
            raise PrecisionUnavailable(
                "the Company has no default currency configured, so its precision is unknown"
            )
        settings = self.get_document("System Settings", "System Settings")
        if not _flag(settings.get(NUMBER_FORMAT_SETTING)):
            raise PrecisionUnavailable(
                f"this Site does not use the Currency number format ({NUMBER_FORMAT_SETTING} is "
                "off), so the precision ERPNext stored the amounts at cannot be established here"
            )
        document = self.get_document("Currency", code)
        number_format = str(document.get("number_format") or "")
        precision = CurrencyPrecision.from_number_format(
            code,
            number_format,
            source=f"erpnext:Currency/{code}.number_format",
        )
        smallest = document.get("smallest_currency_fraction_value")
        if smallest not in (None, "") and _dec(smallest) != precision.minor_unit:
            raise PrecisionUnavailable(
                f"Currency/{code} declares smallest_currency_fraction_value {smallest} but its "
                f"number format {number_format} resolves to {precision.minor_unit}; the platform "
                "will not guess which one ERPNext used"
            )
        return precision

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

        entries = self.gl_entries(name)
        cancelled = [row for row in entries if _flag(row.get("is_cancelled"))]
        if cancelled:
            return PostingVerification(
                verified=False,
                doctype=doctype,
                document_name=name,
                docstatus=docstatus,
                gl_entry_count=len(entries),
                detail=(
                    f"{len(cancelled)} cancelled GL entries reference a submitted document, which "
                    "is an integrity anomaly"
                ),
            )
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
