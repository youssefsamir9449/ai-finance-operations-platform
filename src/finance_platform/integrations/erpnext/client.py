"""ERPNext over its REST API.

Posting is only ever confirmed by reading the document back and checking its GL entries. The
submit response alone is not evidence that an accounting effect happened.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from urllib.parse import quote, unquote

from pydantic import SecretStr

from finance_platform.domain.finance_processes.ap_invoice import (
    PostingVerification,
    SupplierInvoicePayload,
    financial_projection_of_document,
    first_projection_difference,
)
from finance_platform.domain.gl import (
    GL_ENTRY_FIELDS,
    VOUCHER_TYPE,
    UnsupportedTreatment,
    expected_gl,
    verify_gl,
)
from finance_platform.domain.precision import (
    PRECISION_METHOD,
    CurrencyPrecision,
    PrecisionConfiguration,
    PrecisionUnavailable,
    resolve_gl_entry_precision,
)
from finance_platform.domain.idempotency import (
    IdempotencyStore,
    IdempotencyStoreUnavailable,
    IdempotentWriter,
)
from finance_platform.integrations.base import (
    MalformedResponse,
    PermanentError,
    VerificationError,
    json_body,
)
from finance_platform.integrations.frappe.client import FrappeClient
from finance_platform.logging import get_logger

log = get_logger("finance_platform.integrations.erpnext")

#: How many GL Entry rows are requested per page. Completeness is established by paging until a
#: short page, so a server-side cap on the page length cannot hide a row behind the first page.
GL_PAGE_SIZE = 100
#: Beyond this many entries for one voucher the result is not one document's postings, and the
#: platform refuses rather than verifying a partial view of an implausibly large set.
GL_MAX_ENTRIES = 2000


#: The query parameters each customer-Site route may carry. It is this client's own policy: a
#: parameter added for the agency or CRM boundary must never widen what a customer Site will accept,
#: and a new route needs its parameters declared here deliberately.
ERP_ROUTE_PARAMS: dict[str, frozenset[str]] = {
    "list": frozenset({"filters", "fields", "limit_page_length", "limit_start", "order_by"}),
    "count": frozenset({"filters"}),
    "get": frozenset(),
    "create": frozenset(),
    "update": frozenset(),
    "submit": frozenset(),
    "precision": frozenset({"company", "currency", "field"}),
    "probe": frozenset({"fields", "limit_page_length"}),
}

#: The one metadata probe a customer Site answers: a single name column, one row. It is a route of its
#: own so it cannot be used to read anything else, and it is authorized like a read.
PROBE_PARAMS: frozenset[str] = frozenset({"fields", "limit_page_length"})
PROBE_FIELDS: tuple[str, ...] = ("name",)


class ErpRequestRefused(PermanentError):
    """A request was refused before it was sent: this client does not send that."""

    def __init__(self, operation: str, message: str) -> None:
        super().__init__("erpnext", operation, message)


@dataclass(frozen=True)
class ErpRoute:
    """One route a customer Site client may send: the operation, the DocType and the document."""

    operation: str
    doctype: str = ""
    name: str = ""


def erp_route(method: str, path: str, *, api_version: str) -> ErpRoute | None:
    """Parse a customer-Site path, or None if it is not one of the routes below.

    Everything a customer Site legitimately answers is named here and nothing else is: the resource
    routes, the v2 count, the submit route for the configured API version, the one precision method,
    and the metadata probe. A traversal, an absolute or protocol-relative URL, an arbitrary
    `/api/method/...` RPC and the submit route of the other API version all return None.
    """
    verb = str(method or "").upper()
    raw = str(path or "").strip()
    if "://" in raw or raw.startswith("//"):
        return None
    segments = [segment for segment in unquote(raw).split("/") if segment]
    if not segments or segments[0] != "api":
        return None
    if any(segment in {".", ".."} or "?" in segment or "#" in segment for segment in segments):
        # A traversal or an embedded query in a segment is not a route this client builds, and a path
        # it did not build is not one it will send.
        return None
    if len(segments) >= 2 and segments[1] == "resource":
        if len(segments) == 3:
            if verb == "GET":
                return ErpRoute("list", segments[2])
            if verb == "POST":
                return ErpRoute("create", segments[2])
        elif len(segments) == 4:
            if verb == "GET":
                return ErpRoute("get", segments[2], segments[3])
            if verb == "PUT":
                return ErpRoute("update", segments[2], segments[3])
        return None
    if len(segments) == 5 and segments[1] == "v2" and segments[2] == "doctype":
        if segments[4] == "count" and verb == "GET":
            return ErpRoute("count", segments[3])
        return None
    if (
        len(segments) == 7
        and segments[1] == "v2"
        and segments[2] == "document"
        and segments[5] == "method"
        and segments[6] == "submit"
        and verb == "POST"
        and api_version == "v2"
    ):
        return ErpRoute("submit", segments[3], segments[4])
    if len(segments) == 3 and segments[1] == "method":
        method_name = segments[2]
        if verb == "POST" and api_version == "v1" and method_name == "frappe.client.submit":
            return ErpRoute("submit")
        if verb == "GET" and method_name == PRECISION_METHOD:
            return ErpRoute("precision")
        return None
    return None


def _check_json_list(raw: Any, label: str, operation: str) -> None:
    """A JSON-encoded list parameter, or a refusal: a shape the boundary cannot read is not sent."""
    if raw is None:
        return
    value = raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise ErpRequestRefused(
                operation, f"the {label} parameter is not valid JSON: {exc}"
            ) from exc
    if not isinstance(value, (list, tuple)):
        raise ErpRequestRefused(
            operation, f"the {label} parameter must be a list, not {type(value).__name__}"
        )


class GLResultIncomplete(VerificationError):
    """The GL set for a voucher could not be established completely."""


class GLResponseMalformed(GLResultIncomplete):
    """A GL response arrived but does not have the shape the contract requires.

    A subclass of the incompleteness error so every caller that already refuses an incomplete set
    refuses this too, while the message still says which of the two happened.
    """


class PostingUnverifiable(VerificationError):
    """A posting cannot be verified against the expected accounting effect."""


@dataclass(frozen=True)
class DraftResult:
    document: Mapping[str, Any]
    created: bool


class ErpNextClient(FrappeClient):
    """ERPNext for one customer Site: reads, drafts, submission and GL verification.

    Everything HTTP-generic comes from `FrappeClient`. What is specific here is the GL contract: which
    fields are required, how completeness is established, how precision is resolved, and the one
    verification path that may report a posting as verified.
    """

    service = "erpnext"

    def __init__(
        self,
        base_url: str,
        *,
        api_key: SecretStr | str,
        api_secret: SecretStr | str,
        timeout: float = 20.0,
        api_version: str = "v2",
        idempotency: IdempotencyStore | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(
            base_url,
            api_key=api_key,
            api_secret=api_secret,
            timeout=timeout,
            api_version=api_version,
            **kw,
        )
        self._writer = IdempotentWriter(store=idempotency) if idempotency is not None else None

    # -- the request boundary --------------------------------------------
    #: The query parameters each route may carry, declared in this module and nowhere else.
    ROUTE_PARAMS = ERP_ROUTE_PARAMS

    def _operation_for(self, route: ErpRoute) -> str | None:
        """The platform operation a customer-Site route requires, or None for the metadata probe."""
        return {
            "list": self.READ_OPERATION,
            "get": self.READ_OPERATION,
            "create": self.WRITE_OPERATION,
            "update": self.WRITE_OPERATION,
            "count": self.GL_READ_OPERATION,
            "submit": self.SUBMIT_OPERATION,
            "precision": self.GL_READ_OPERATION,
            "probe": self.READ_OPERATION,
        }[route.operation]

    def _check_probe_shape(self, params: Mapping[str, Any] | None, operation: str) -> None:
        """The metadata probe is one name column and one row, or it is not the probe."""
        supplied = dict(params or {})
        if set(supplied) != PROBE_PARAMS:
            raise ErpRequestRefused(
                operation,
                "the metadata probe carries exactly "
                + ", ".join(sorted(PROBE_PARAMS))
                + f", not {sorted(supplied)}",
            )
        try:
            fields = json.loads(str(supplied.get("fields")))
        except ValueError as exc:
            raise ErpRequestRefused(operation, f"the probe field list is not JSON: {exc}") from exc
        if list(fields) != list(PROBE_FIELDS):
            raise ErpRequestRefused(
                operation, f"the metadata probe asks for {PROBE_FIELDS}, not {fields!r}"
            )
        if str(supplied.get("limit_page_length")) != "1":
            raise ErpRequestRefused(operation, "the metadata probe reads one row")

    def request(self, method, path, *, params=None, json=None, **kw):  # type: ignore[no-untyped-def]
        """Send one request for a customer Site, or refuse it.

        The typed methods authorize before they build a request; this is the same authority checked
        where the request is actually built, so a caller holding the client cannot send a route the
        typed methods would never have allowed - and cannot submit without the submit operation, read
        GL entries with a plain document read, or reach an arbitrary RPC path.
        """
        route = erp_route(method, path, api_version=self._api_version)
        if route is None:
            raise ErpRequestRefused(
                f"{method} {path}",
                "a customer Site client sends only the resource routes, the v2 count, the submit "
                f"route of its configured API version ({self._api_version}), the precision method and "
                "the metadata probe",
            )
        operation = f"{route.operation} {route.doctype}".strip()
        supplied = dict(params or {})
        if route.operation == "list" and set(supplied) == PROBE_PARAMS:
            route = ErpRoute("probe", route.doctype)
            operation = f"probe {route.doctype}"
            self._check_probe_shape(supplied, operation)
        else:
            unknown = set(supplied) - self.ROUTE_PARAMS[route.operation]
            if unknown:
                raise ErpRequestRefused(
                    operation,
                    f"a customer Site request does not send {sorted(unknown)}: a parameter this "
                    "client does not understand is one it cannot reason about",
                )
        if route.operation in {"list", "count"}:
            _check_json_list(supplied.get("filters"), "filters", operation)
        if route.operation == "list":
            _check_json_list(supplied.get("fields"), "fields", operation)
        if route.operation == "precision":
            self._check_precision_parameters(supplied, operation)
        self._authorize(self._operation_for(route))
        return super().request(method, path, params=params, json=json, **kw)

    def _check_precision_parameters(self, params: Mapping[str, Any], operation: str) -> None:
        """The precision method takes a Company, a currency and one field name - nothing else."""
        supplied = dict(params)
        if set(supplied) != self.ROUTE_PARAMS["precision"]:
            raise ErpRequestRefused(
                operation,
                "the precision method takes company, currency and field, not "
                + str(sorted(supplied)),
            )
        if str(supplied.get("field")) not in {"debit", "credit"}:
            raise ErpRequestRefused(
                operation, f"{supplied.get('field')!r} is not a precision field this client reads"
            )

    # -- the GL-specific error contract ----------------------------------
    def find_documents(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 20,
        limit_start: int = 0,
        order_by: str | None = None,
    ) -> list[Mapping[str, Any]]:
        """A malformed list is a GL refusal, not a generic one, so callers keep one error type."""
        try:
            return super().find_documents(
                doctype,
                filters,
                fields=fields,
                limit=limit,
                limit_start=limit_start,
                order_by=order_by,
            )
        except MalformedResponse as exc:
            raise GLResponseMalformed(
                f"the {doctype} list response was malformed: {exc.message}"
            ) from exc

    def count_documents(self, doctype: str, filters: Sequence[Sequence[Any]]) -> int:
        try:
            return super().count_documents(doctype, filters)
        except MalformedResponse as exc:
            raise GLResultIncomplete(exc.message) from exc

    def gl_entries(
        self,
        voucher_no: str,
        *,
        company: str,
        voucher_type: str = VOUCHER_TYPE,
        page_size: int = GL_PAGE_SIZE,
        max_entries: int = GL_MAX_ENTRIES,
    ) -> list[dict[str, Any]]:
        """Every GL Entry for one voucher of one type in one Company, with every field needed.

        The three filters are passed explicitly and are identical for the count and for every page,
        so a row belonging to another voucher type or Company cannot be counted or returned. A
        single request cannot establish completeness: the count is read first, the pages are walked
        in a stable order, a probe beyond the counted rows looks for one more, and the count is
        re-read afterwards. Any inconsistency refuses the set rather than returning part of it.
        """
        if not voucher_no:
            raise GLResultIncomplete("no voucher number was supplied, so no GL set can be read")
        if not company:
            raise GLResultIncomplete(
                "no Company was supplied, so the GL set would be read across Companies"
            )
        if not voucher_type:
            raise GLResultIncomplete(
                "no voucher type was supplied, so the GL set would mix document types"
            )
        filters = [
            ["voucher_no", "=", voucher_no],
            ["voucher_type", "=", voucher_type],
            ["company", "=", company],
        ]
        initial = self.count_documents("GL Entry", filters)
        if initial > max_entries:
            raise GLResultIncomplete(
                f"the Site reports {initial} GL entries for {voucher_no}, beyond the {max_entries} "
                "this contract verifies; the platform cannot verify a set it will not read in full"
            )

        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        while len(collected) < initial:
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
                    f"the Site reported {initial} GL entries for {voucher_no} but returned "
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
        if len(collected) != initial:
            raise GLResultIncomplete(
                f"the Site reported {initial} GL entries for {voucher_no} and {len(collected)} were "
                "read; the result is incomplete"
            )

        # A count that is too low would stop the walk early, so look for one more row past the
        # counted range before trusting the set.
        self._probe_beyond_count(filters, initial, voucher_no)
        final = self.count_documents("GL Entry", filters)
        if final != initial:
            raise GLResultIncomplete(
                f"the GL row count for {voucher_no} changed from {initial} to {final} while it was "
                "being read; the set is not stable"
            )
        return collected

    def _probe_beyond_count(
        self, filters: Sequence[Sequence[Any]], initial: int, voucher_no: str
    ) -> None:
        """Look for one row past the counted range, and insist on a well-formed answer.

        The probe is the only check that catches an under-reported count, so its response is read
        strictly: an empty list means the count was complete, one named row means it was not, and
        anything else - null, a missing property, a non-list, an unnamed row, or more rows than the
        one that was asked for - is a malformed answer and refuses the set. A malformed answer is
        never read as "no extra row".
        """
        beyond = self.find_documents(
            "GL Entry",
            filters,
            fields=["name"],
            limit=1,
            limit_start=initial,
            order_by="name asc",
        )
        if not beyond:
            return
        if len(beyond) > 1:
            raise GLResponseMalformed(
                f"the one-row probe for {voucher_no} returned {len(beyond)} rows, so the Site does "
                "not honour the requested limit and completeness cannot be established"
            )
        name = beyond[0].get("name")
        if not isinstance(name, str) or not name.strip():
            raise GLResponseMalformed(
                f"the probe for {voucher_no} returned a row without a usable name, so the answer "
                "cannot be interpreted"
            )
        raise GLResultIncomplete(
            f"the Site reported {initial} GL entries for {voucher_no} but a further row exists "
            f"beyond that range ({name}); the count cannot be trusted"
        )

    def currency_precision(self, *, company: str, currency: str) -> CurrencyPrecision:
        """The Company's monetary precision for both GL Entry amount fields.

        Standard Frappe REST cannot supply this: `DefaultValue` is a child table with no standalone
        read permission and `System Settings` is readable only by System Manager. The configuration
        therefore comes from a narrowly scoped Site-side method, and the platform re-derives the
        precision from the reported inputs and rejects any disagreement with what the Site resolved.

        `debit` and `credit` are asked for separately and each is validated on its own metadata, then
        their resolved precisions are required to agree. One field's answer is never applied to the
        other, and there is no fallback to reading `System Settings` or `DefaultValue` directly.
        """
        code = (currency or "").strip().upper()
        if not company or not code:
            raise PrecisionUnavailable(
                "the Company and its default currency are both required to resolve precision"
            )
        debit = self._precision_configuration(company=company, currency=code, field_name="debit")
        credit = self._precision_configuration(company=company, currency=code, field_name="credit")
        return resolve_gl_entry_precision(debit, credit)

    def _precision_configuration(
        self, *, company: str, currency: str, field_name: str
    ) -> PrecisionConfiguration:
        self._authorize(self.READ_OPERATION)
        response = self.request(
            "GET",
            f"/api/method/{PRECISION_METHOD}",
            params={"company": company, "currency": currency, "field": field_name},
            idempotent=True,
            operation=f"read GL precision configuration for {field_name}",
        )
        body = json_body(response, service=self.service, operation="currency_precision")
        if not isinstance(body, Mapping) or "message" not in body:
            raise PrecisionUnavailable(
                "the precision endpoint did not return a message envelope, so the configuration "
                "cannot be read"
            )
        return PrecisionConfiguration.from_site_response(
            body["message"],
            company=company,
            currency=currency,
            field_name=field_name,
        )

    # -- idempotent draft creation ---------------------------------------
    def ensure_draft(
        self,
        doctype: str,
        document: Mapping[str, Any],
        *,
        match_filters: Sequence[Sequence[Any]],
        idempotency_key: str = "",
    ) -> DraftResult:
        """Return the draft this logical write already produced, or create it once.

        The durable record is what makes this safe to retry; the pre-read is only an adoption step
        for a draft that already exists. A client composed without a store refuses the write instead
        of creating a document nothing would remember, and an interrupted attempt is recorded as
        uncertain rather than retried into a duplicate.

        `idempotency_key` defaults to a key derived from the Doctype and the match filters, which is
        the caller's statement of business identity.
        """
        if self._writer is None:
            raise IdempotencyStoreUnavailable(
                f"ensure_draft({doctype}) requires a durable idempotency store; none was "
                "configured, so the write is refused rather than performed without a record"
            )
        key = idempotency_key or "draft:" + ":".join(
            [doctype, *[f"{condition[0]}={condition[2]}" for condition in match_filters]]
        )
        if not match_filters and not idempotency_key:
            raise IdempotencyStoreUnavailable(
                f"ensure_draft({doctype}) needs either match filters or an explicit idempotency "
                "key; without one there is no logical write to be idempotent about"
            )

        def find_existing() -> str | None:
            existing = self.find_documents(doctype, match_filters, limit=5)
            drafts = [row for row in existing if int(row.get("docstatus", 0)) == 0]
            if not drafts:
                return None
            name = str(drafts[0]["name"])
            log.info("reusing existing draft", extra={"doctype": doctype, "document": name})
            return name

        created: dict[str, Any] = {}

        def create() -> str:
            created_document = self.create_document(doctype, document)
            created.update(created_document)
            return str(created_document["name"])

        result = self._writer.write(
            key=key,
            operation=f"erpnext.ensure_draft.{doctype}",
            payload=dict(document),
            create=create,
            find_existing=find_existing,
            reconcile=lambda: find_existing(),
        )
        if result.created and created:
            # The create response is the document this call wrote; a read-back is only needed when
            # the document was already there.
            return DraftResult(document=created, created=True)
        return DraftResult(
            document=self.get_document(doctype, result.remote_ref), created=False
        )

    # -- verification ----------------------------------------------------
    def verify_posted(
        self,
        doctype: str,
        name: str,
        *,
        financial: Mapping[str, Any],
        precision: CurrencyPrecision,
        company: str,
        voucher_type: str = VOUCHER_TYPE,
    ) -> PostingVerification:
        """Confirm the expected accounting effect, not just the response.

        This is the only successful verification path. It compares the document against the approved
        financial content and the GL entries against the postings that content implies, using the
        Company's resolved precision and the exact voucher number, voucher type and Company. There is
        no balance-only success here: a balanced journal allocated to the wrong account, party or
        dimension fails, and a caller that cannot supply the approved content and the precision gets
        a refusal rather than a weaker check.
        """
        if not financial:
            raise PostingUnverifiable(
                "no approved financial content was supplied, so the expected accounting effect "
                "cannot be derived"
            )
        if not company:
            raise PostingUnverifiable(
                "no Company was supplied, so the GL entries cannot be attributed"
            )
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

        difference = first_projection_difference(
            financial, financial_projection_of_document(document)
        )
        if difference:
            return PostingVerification(
                verified=False,
                doctype=doctype,
                document_name=name,
                docstatus=docstatus,
                gl_entry_count=0,
                detail=f"the document does not reproduce the approved content: {difference}",
            )

        try:
            expected = expected_gl(financial, precision=precision)
        except UnsupportedTreatment as exc:
            return PostingVerification(
                verified=False,
                doctype=doctype,
                document_name=name,
                docstatus=docstatus,
                gl_entry_count=0,
                detail=f"the approved document implies postings this platform cannot reconcile: {exc}",
            )

        entries = self.gl_entries(name, company=company, voucher_type=voucher_type)
        result = verify_gl(
            entries,
            expected,
            company=company,
            voucher_no=name,
            precision=precision,
            voucher_type=voucher_type,
        )
        return PostingVerification(
            verified=result.verified,
            doctype=doctype,
            document_name=name,
            docstatus=docstatus,
            gl_entry_count=result.actual_count,
            detail=result.detail,
            reasons=result.reasons,
        )

    def require_posted(
        self,
        doctype: str,
        name: str,
        *,
        financial: Mapping[str, Any],
        precision: CurrencyPrecision,
        company: str,
        voucher_type: str = VOUCHER_TYPE,
    ) -> PostingVerification:
        verification = self.verify_posted(
            doctype,
            name,
            financial=financial,
            precision=precision,
            company=company,
            voucher_type=voucher_type,
        )
        if not verification.verified:
            raise VerificationError(verification.detail)
        return verification
