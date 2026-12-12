"""ERPNext over its REST API.

Posting is only ever confirmed by reading the document back and checking its GL entries. The
submit response alone is not evidence that an accounting effect happened.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, Sequence, cast
from urllib.parse import quote, unquote

import httpx
from pydantic import SecretStr

from finance_platform.domain.finance_processes.ap_invoice import (
    PostingVerification,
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
    TransientError,
    VerificationError,
    json_body,
)
from finance_platform.integrations.frappe.client import FrappeClient
from finance_platform.logging import get_logger
from finance_platform.security.context import AuthorizationError

log = get_logger("finance_platform.integrations.erpnext")

#: How many GL Entry rows are requested per page. Completeness is established by paging until a
#: short page, so a server-side cap on the page length cannot hide a row behind the first page.
GL_PAGE_SIZE = 100
#: Beyond this many entries for one voucher the result is not one document's postings, and the
#: platform refuses rather than verifying a partial view of an implausibly large set.
GL_MAX_ENTRIES = 2000

#: A customer-Site method, not part of standard Frappe REST. The Site-side extension contract
#: is documented separately and must be installed and authorised on each customer Site.
PURCHASE_INVOICE_MATCH_METHOD = "finance_platform.api.find_purchase_invoice_matches"
PURCHASE_INVOICE_MATCH_CONTRACT = "finance-platform.purchase-invoice-match.v2"
PURCHASE_INVOICE_MATCH_MAX_ROWS = 2

#: The Site-side atomic ensure capability. It decides, inside one database transaction, whether the
#: identity is created or already exists; the platform's match-then-create is no longer what prevents
#: a duplicate.
PURCHASE_INVOICE_ENSURE_METHOD = "finance_platform.api.ensure_purchase_invoice_draft"
PURCHASE_INVOICE_ENSURE_CONTRACT = "finance-platform.purchase-invoice-ensure.v1"
#: What the Site says about the capability it implements, so readiness can refuse a Site that cannot
#: honour the contract instead of discovering it at write time.
PURCHASE_INVOICE_CAPABILITY_METHOD = "finance_platform.api.purchase_invoice_identity_capability"
PURCHASE_INVOICE_CAPABILITY_CONTRACT = "finance-platform.purchase-invoice-identity-capability.v3"
PURCHASE_INVOICE_VALIDATE_HOOK = "finance_platform_erpnext.identity.reserve_on_validate"


#: The query parameters each customer-Site route may carry. It is this client's own policy: a
#: parameter added for the agency or CRM boundary must never widen what a customer Site will accept,
#: and a new route needs its parameters declared here deliberately.
@dataclass(frozen=True)
class CustomerDocTypePolicy:
    """One reviewed customer DocType policy, applied by typed calls and the HTTP boundary."""

    operation_authorities: Mapping[str, str]
    response_checks: Mapping[str, str]
    company_scoped: bool

    @property
    def supports_submission(self) -> bool:
        return "submit" in self.operation_authorities

    @property
    def read_only(self) -> bool:
        return not bool({"create", "update", "submit"} & self.operation_authorities.keys())


#: Complete customer accounting allowlist. A missing DocType or operation is denied by default.
CUSTOMER_DOCTYPE_POLICY: Mapping[str, CustomerDocTypePolicy] = MappingProxyType({
    "Purchase Invoice": CustomerDocTypePolicy(
        operation_authorities=MappingProxyType({
            "list": "read", "get": "read", "probe": "read", "match": "read",
            "capability": "read",
            "create": "write", "update": "write", "submit": "submit",
            "ensure": "write",
        }),
        response_checks=MappingProxyType({
            "list": "company_rows", "probe": "metadata_name_only",
            "match": "complete_purchase_invoice_match",
            "capability": "capability_contract",
            "get": "document_identity_company", "create": "draft_document_company",
            "update": "owned_draft_update", "submit": "owned_submit",
            "ensure": "atomic_ensure_result",
        }),
        company_scoped=True,
    ),
    "GL Entry": CustomerDocTypePolicy(
        operation_authorities=MappingProxyType({
            "list": "gl_read", "get": "gl_read", "count": "gl_read",
            "probe": "gl_read", "precision": "gl_read",
        }),
        response_checks=MappingProxyType({
            "list": "company_rows", "get": "document_identity_company",
            "count": "count_envelope", "probe": "name_only_metadata_or_completeness",
            "precision": "company_currency_precision",
        }),
        company_scoped=True,
    ),
})

# Compatibility views only. Enforcement reads CUSTOMER_DOCTYPE_POLICY directly.
COMPANY_SCOPED_DOCTYPES: frozenset[str] = frozenset(
    name for name, policy in CUSTOMER_DOCTYPE_POLICY.items() if policy.company_scoped
)
SUBMITTABLE_DOCTYPES: frozenset[str] = frozenset(
    name for name, policy in CUSTOMER_DOCTYPE_POLICY.items() if policy.supports_submission
)


@dataclass(frozen=True)
class ErpNextCompanyBinding:
    """Immutable Company scope from a trusted Site/legal-entity registry result."""

    customer_id: str
    site: str
    site_base_url: str
    secret_path: str
    legal_entity: str
    company: str
    currency: str

    def __post_init__(self) -> None:
        required = cast(
            "tuple[tuple[str, object], ...]",
            (
                ("customer", self.customer_id), ("Site", self.site), ("Site URL", self.site_base_url),
                ("credential reference", self.secret_path), ("legal entity", self.legal_entity),
                ("Company", self.company), ("Company currency", self.currency),
            ),
        )
        for label, value in required:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"an ERPNext Company binding requires an explicit {label}")

    @classmethod
    def from_site_binding(cls, binding: Any) -> "ErpNextCompanyBinding":
        """Copy the authoritative SiteBindingInfo fields, never values from a financial payload."""
        return cls(
            customer_id=binding.customer_id, site=binding.site, site_base_url=binding.site_base_url,
            secret_path=binding.secret_path, legal_entity=binding.legal_entity,
            company=binding.company, currency=binding.company_currency,
        )


ERP_ROUTE_PARAMS: dict[str, frozenset[str]] = {
    "list": frozenset({"filters", "fields", "limit_page_length", "limit_start", "order_by"}),
    "count": frozenset({"filters"}),
    "get": frozenset(),
    "create": frozenset(),
    "update": frozenset(),
    "submit": frozenset(),
    "precision": frozenset({"company", "currency", "field"}),
    "match": frozenset({"company", "bill_no", "supplier"}),
    "ensure": frozenset(),
    "capability": frozenset(),
    "probe": frozenset({"fields", "limit_page_length"}),
}

#: The one metadata probe a customer Site answers: a single name column, one row. It is a route of its
#: own so it cannot be used to read anything else, and it is authorized like a read.
PROBE_PARAMS: frozenset[str] = frozenset({"fields", "limit_page_length"})
PROBE_FIELDS: tuple[str, ...] = ("name",)


#: Sentinel for the header parameter of ErpNextClient.request. The parameter exists only so the
#: override keeps the adapter's request() signature; supplying it is refused, exactly as an
#: unexpected keyword argument always was.
_NO_CALLER_HEADERS: object = object()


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


def _canonical_erp_path(route: ErpRoute, *, api_version: str) -> str:
    """Return the canonical path spelling for a parsed customer-Site route."""
    doctype = quote(route.doctype, safe="")
    name = quote(route.name, safe="")
    if route.operation in {"list", "create", "probe"}:
        return f"/api/resource/{doctype}"
    if route.operation in {"get", "update"}:
        return f"/api/resource/{doctype}/{name}"
    if route.operation == "count":
        return f"/api/v2/doctype/{doctype}/count"
    if route.operation == "submit" and api_version == "v1":
        return "/api/method/frappe.client.submit"
    if route.operation == "submit" and api_version == "v2":
        return f"/api/v2/document/{doctype}/{name}/method/submit"
    if route.operation == "precision":
        return f"/api/method/{PRECISION_METHOD}"
    if route.operation == "match":
        return f"/api/method/{PURCHASE_INVOICE_MATCH_METHOD}"
    if route.operation == "ensure":
        return f"/api/method/{PURCHASE_INVOICE_ENSURE_METHOD}"
    if route.operation == "capability":
        return f"/api/method/{PURCHASE_INVOICE_CAPABILITY_METHOD}"
    raise ValueError(f"no canonical path for {route.operation!r}")


def erp_route(method: object, path: object, *, api_version: str) -> ErpRoute | None:
    """Parse a canonical customer-Site path, refusing ambiguous spellings and normalization tricks."""
    if not isinstance(method, str) or not isinstance(path, str):
        return None
    verb, raw = method.upper(), path
    if (
        verb not in {"GET", "POST", "PUT"}
        or not raw
        or raw != raw.strip()
        or not raw.startswith("/")
        or raw.startswith("//")
        or "//" in raw
        or any(ch in raw for ch in ("?", "#", chr(92), chr(0)))
        or any(ord(ch) < 32 for ch in raw)
    ):
        return None
    try:
        decoded = unquote(raw, errors="strict")
    except UnicodeDecodeError:
        return None
    if "%" in decoded or any(ch in decoded for ch in ("?", "#", chr(92), chr(0))):
        return None
    if any(ord(ch) < 32 for ch in decoded):
        return None
    segments = decoded.split("/")[1:]
    if not segments or any(not item or item in {".", ".."} for item in segments):
        return None
    if segments[0] != "api":
        return None

    route: ErpRoute | None = None
    if len(segments) == 3 and segments[1] == "resource":
        if verb == "GET":
            route = ErpRoute("list", segments[2])
        elif verb == "POST":
            route = ErpRoute("create", segments[2])
    elif len(segments) == 4 and segments[1] == "resource":
        if verb == "GET":
            route = ErpRoute("get", segments[2], segments[3])
        elif verb == "PUT":
            route = ErpRoute("update", segments[2], segments[3])
    elif (
        len(segments) == 5 and segments[1] == "v2"
        and segments[2] == "doctype" and segments[4] == "count" and verb == "GET"
    ):
        route = ErpRoute("count", segments[3])
    elif (
        len(segments) == 7 and segments[1] == "v2"
        and segments[2] == "document" and segments[5] == "method"
        and segments[6] == "submit" and verb == "POST" and api_version == "v2"
    ):
        route = ErpRoute("submit", segments[3], segments[4])
    elif len(segments) == 3 and segments[1] == "method":
        if verb == "POST" and api_version == "v1" and segments[2] == "frappe.client.submit":
            route = ErpRoute("submit")
        elif verb == "GET" and segments[2] == PRECISION_METHOD:
            route = ErpRoute("precision")
        elif verb == "GET" and segments[2] == PURCHASE_INVOICE_MATCH_METHOD:
            route = ErpRoute("match", "Purchase Invoice")
        elif verb == "POST" and segments[2] == PURCHASE_INVOICE_ENSURE_METHOD:
            route = ErpRoute("ensure", "Purchase Invoice")
        elif verb == "GET" and segments[2] == PURCHASE_INVOICE_CAPABILITY_METHOD:
            route = ErpRoute("capability", "Purchase Invoice")
    if route is None:
        return None
    if raw not in {_canonical_erp_path(route, api_version=api_version), decoded}:
        return None
    return route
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
class EnsureResult:
    """What the Site said it did: the invoice it returned, and whether this request created it."""

    document: Mapping[str, Any]
    created: bool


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
        company_binding: ErpNextCompanyBinding | None = None,
        idempotency: IdempotencyStore | None = None,
        **kw: Any,
    ) -> None:
        # FrappeClient invokes ensure_authorizer dynamically during construction.
        self._company_binding = company_binding
        super().__init__(
            base_url,
            api_key=api_key,
            api_secret=api_secret,
            timeout=timeout,
            api_version=api_version,
            **kw,
        )
        self._writer = IdempotentWriter(store=idempotency) if idempotency is not None else None

    @property
    def company_binding(self) -> ErpNextCompanyBinding | None:
        return self._company_binding

    @property
    def company(self) -> str | None:
        return self._company_binding.company if self._company_binding else None

    @property
    def company_currency(self) -> str | None:
        return self._company_binding.currency.strip().upper() if self._company_binding else None

    def ensure_authorizer(self, authorizer, *, allow_same_authority: bool = True) -> None:  # type: ignore[no-untyped-def]
        """Require the authorizer to match the immutable registry-resolved legal entity."""
        from finance_platform.security.authorization import AuthorizationBoundary, DenyAllAuthorizer

        if isinstance(authorizer, DenyAllAuthorizer):
            super().ensure_authorizer(authorizer, allow_same_authority=allow_same_authority)
            return
        binding = self._company_binding
        if binding is not None:
            if getattr(authorizer, "boundary", None) is not AuthorizationBoundary.CUSTOMER:
                raise AuthorizationError("a Company-bound customer ERPNext client requires a customer authority")
            expected = {
                "customer_id": binding.customer_id, "site": binding.site,
                "transport_base_url": binding.site_base_url, "legal_entity": binding.legal_entity,
                "company": binding.company, "company_currency": binding.currency.strip().upper(),
                "credential_ref": binding.secret_path,
            }
            for attribute, value in expected.items():
                if getattr(authorizer, attribute, None) != value:
                    raise AuthorizationError(
                        f"the customer authority {attribute} does not match the immutable Company binding"
                    )
        super().ensure_authorizer(authorizer, allow_same_authority=allow_same_authority)

    # -- the request boundary --------------------------------------------
    #: The query parameters each route may carry, declared in this module and nowhere else.
    ROUTE_PARAMS = ERP_ROUTE_PARAMS

    def _policy_for(self, doctype: str, operation: str) -> tuple[CustomerDocTypePolicy, str]:
        policy = CUSTOMER_DOCTYPE_POLICY.get(doctype)
        if policy is None:
            raise ErpRequestRefused(
                operation, f"customer ERPNext access is not enabled for DocType {doctype!r}"
            )
        authority = policy.operation_authorities.get(operation)
        if authority is None:
            raise ErpRequestRefused(
                operation, f"customer ERPNext {operation} is not enabled for DocType {doctype!r}"
            )
        return policy, authority

    def _operation_for(self, route: ErpRoute) -> str | None:
        doctype = "GL Entry" if route.operation == "precision" else route.doctype
        _policy, authority = self._policy_for(doctype, route.operation)
        if authority == "submit" and self.SUBMIT_OPERATION is None:
            return None
        attribute = {
            "read": "READ_OPERATION",
            "gl_read": "GL_READ_OPERATION",
            "write": "WRITE_OPERATION",
            "submit": "SUBMIT_OPERATION",
        }[authority]
        return getattr(self, attribute)

    def _authorize_typed_operation(self, doctype: str, operation: str) -> None:
        """Typed helpers use the same customer DocType policy as request()."""
        self._authorize(self._operation_for(ErpRoute(operation, doctype)))

    def _require_company(self, doctype: str, operation: str) -> str:
        if self._company_binding is None:
            raise ErpRequestRefused(
                operation, f"{doctype} is Company-scoped but this client has no verified Company binding"
            )
        return self._company_binding.company

    @staticmethod
    def _filters_value(raw: Any, operation: str) -> list[Any]:
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            raise ErpRequestRefused(operation, f"the filters parameter is not valid JSON: {exc}") from exc
        if value is None:
            return []
        if not isinstance(value, list):
            raise ErpRequestRefused(operation, "Company-scoped filters must be a JSON list")
        return cast("list[Any]", value)

    def _company_filters(self, params: dict[str, Any], *, doctype: str, operation: str) -> None:
        company = self._require_company(doctype, operation)
        filters = self._filters_value(params.get("filters", "[]"), operation)
        checked: list[list[Any]] = []
        saw_company = False
        for condition in filters:
            if not isinstance(condition, (list, tuple)) or len(cast("Sequence[Any]", condition)) != 3:
                raise ErpRequestRefused(operation, "Company filters must be three-part flat conditions")
            field_name, operator, value = cast("tuple[Any, Any, Any]", condition)
            if not isinstance(field_name, str) or not isinstance(operator, str):
                raise ErpRequestRefused(operation, "filter fields and operators must be strings")
            if field_name.casefold() == "company":
                if field_name != "company" or saw_company:
                    raise ErpRequestRefused(operation, "Company filter must use one canonical company field")
                saw_company = True
                if operator != "=" or value != company:
                    raise ErpRequestRefused(operation, f"Company filter must be exactly company = {company!r}")
            checked.append(list(cast("Sequence[Any]", condition)))
        if not saw_company:
            checked.append(["company", "=", company])
        params["filters"] = json.dumps(checked)

    def _include_company_field(self, params: dict[str, Any], operation: str) -> None:
        raw = params.get("fields")
        if raw is None:
            # Frappe get_list defaults to name only. Make the internal Company attribution
            # requirement explicit rather than depending on Site-side default projections.
            params["fields"] = json.dumps(["name", "company"])
            return
        try:
            fields = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError) as exc:
            raise ErpRequestRefused(operation, f"the fields parameter is not valid JSON: {exc}") from exc
        if not isinstance(fields, list) or any(
            not isinstance(field, str) for field in cast("list[object]", fields)
        ):
            raise ErpRequestRefused(operation, "Company-scoped fields must be a JSON list of names")
        if "company" not in cast("list[str]", fields):
            params["fields"] = json.dumps([*cast("list[str]", fields), "company"])

    @staticmethod
    def _response_document(response: Any, operation: str) -> Mapping[str, Any]:
        try:
            body = response.json()
        except (ValueError, AttributeError) as exc:
            raise ErpRequestRefused(operation, "the Site returned a non-JSON document") from exc
        if not isinstance(body, Mapping):
            raise ErpRequestRefused(operation, "the Site response did not contain a document object")
        envelope = cast("Mapping[str, Any]", body)
        if not isinstance(envelope.get("data"), Mapping):
            raise ErpRequestRefused(operation, "the Site response did not contain a document object")
        return cast("Mapping[str, Any]", envelope["data"])

    def _check_document_identity(self, document: Mapping[str, Any], *, doctype: str, name: str, operation: str) -> None:
        if document.get("name") != name:
            raise ErpRequestRefused(operation, f"the Site returned a different {doctype} identity")
        if document.get("doctype") != doctype:
            raise ErpRequestRefused(
                operation, f"the Site omitted or returned the wrong DocType for {name!r}"
            )
        policy = CUSTOMER_DOCTYPE_POLICY.get(doctype)
        if policy is None:
            raise ErpRequestRefused(operation, f"customer ERPNext access is not enabled for DocType {doctype!r}")
        if policy.company_scoped and document.get("company") != self._require_company(doctype, operation):
            raise ErpRequestRefused(operation, f"{doctype} is missing Company attribution or belongs to another Company")

    @staticmethod
    def _check_purchase_invoice_business_identity(
        document: Mapping[str, Any],
        *,
        expected_bill_no: str,
        expected_supplier: str,
        operation: str,
    ) -> None:
        """Require the freshly returned Purchase Invoice to prove the exact lookup identity."""
        for field_name, expected in (
            ("bill_no", expected_bill_no),
            ("supplier", expected_supplier),
        ):
            actual = document.get(field_name)
            if not isinstance(actual, str) or actual != expected:
                raise ErpRequestRefused(
                    operation,
                    f"the Purchase Invoice {field_name} does not match the requested supplier invoice identity",
                )

    def _check_document_company(self, document: Mapping[str, Any], *, doctype: str, operation: str) -> None:
        policy = CUSTOMER_DOCTYPE_POLICY.get(doctype)
        if policy is None:
            raise ErpRequestRefused(operation, f"customer ERPNext access is not enabled for DocType {doctype!r}")
        if policy.company_scoped and document.get("company") != self._require_company(doctype, operation):
            raise ErpRequestRefused(operation, "the response Company does not match the immutable binding")

    @staticmethod
    def _reject_caller_docstatus(value: Any, operation: str) -> None:
        """Reject lifecycle control at every depth, including child-table row payloads."""
        visited: set[int] = set()

        def inspect(item: Any) -> None:
            if isinstance(item, Mapping):
                mapping = cast("Mapping[object, object]", item)
                marker = id(mapping)
                if marker in visited:
                    return
                visited.add(marker)
                for key, child in mapping.items():
                    if isinstance(key, str) and key.casefold() == "docstatus":
                        raise ErpRequestRefused(
                            operation, "docstatus is platform-controlled and cannot be supplied by callers"
                        )
                    inspect(child)
            elif isinstance(item, (list, tuple)):
                sequence = cast("Sequence[object]", item)
                marker = id(sequence)
                if marker in visited:
                    return
                visited.add(marker)
                for child in sequence:
                    inspect(child)

        inspect(value)

    @staticmethod
    def _check_draft_docstatus(document: Mapping[str, Any], operation: str) -> None:
        """Require explicit integer Draft status; bools, floats and missing values are not Draft."""
        status = document.get("docstatus")
        if type(status) is not int or status != 0:
            raise ErpRequestRefused(
                operation, "the Purchase Invoice is not explicitly in Draft status (docstatus 0)"
            )

    def _check_probe_shape(self, params: dict[str, Any], operation: str) -> None:
        """Constrain the metadata probe to one name column and exactly one requested row."""
        if set(params) != set(PROBE_PARAMS):
            raise ErpRequestRefused(operation, "the metadata probe requires exactly fields and limit_page_length")

        raw_fields = params.get("fields")
        try:
            fields = json.loads(raw_fields) if isinstance(raw_fields, str) else raw_fields
        except ValueError as exc:
            raise ErpRequestRefused(operation, f"the probe fields parameter is not valid JSON: {exc}") from exc
        if fields != list(PROBE_FIELDS):
            raise ErpRequestRefused(operation, 'the metadata probe may request only fields=["name"]')

        raw_limit = params.get("limit_page_length")
        valid_limit = (isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit == 1)
        valid_limit = valid_limit or (isinstance(raw_limit, str) and raw_limit.strip() == "1")
        if not valid_limit:
            raise ErpRequestRefused(operation, "the metadata probe must request exactly one row")

        params["fields"] = json.dumps(list(PROBE_FIELDS))
        params["limit_page_length"] = 1
    @staticmethod
    def _is_one_name_row_request(params: Mapping[str, Any]) -> bool:
        """Recognize the GL completeness probe, which is filtered and paginated separately.

        This is not the metadata probe: GL uses its ordinary Company/voucher filters and an offset,
        but intentionally requests only the name column to check for a row beyond the reported count.
        """
        raw_fields = params.get("fields")
        try:
            fields = json.loads(raw_fields) if isinstance(raw_fields, str) else raw_fields
        except ValueError:
            return False
        raw_limit = params.get("limit_page_length")
        limit_is_one = (isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit == 1)
        limit_is_one = limit_is_one or (isinstance(raw_limit, str) and raw_limit.strip() == "1")
        return fields == list(PROBE_FIELDS) and limit_is_one


    def _check_company_list(self, response: Any, *, doctype: str, operation: str) -> None:
        """Require a well-formed list whose every row proves the immutable Company."""
        try:
            body = response.json()
        except (ValueError, AttributeError) as exc:
            raise MalformedResponse(
                self.service,
                operation,
                "the Site returned a non-JSON Company-scoped list response",
            ) from exc
        if not isinstance(body, Mapping):
            raise MalformedResponse(
                self.service,
                operation,
                "the Site returned a malformed Company-scoped list envelope",
            )
        envelope = cast("Mapping[str, Any]", body)
        rows = envelope.get("data")
        if not isinstance(rows, list):
            raise MalformedResponse(
                self.service,
                operation,
                "the Site returned a malformed Company-scoped list envelope",
            )
        policy = CUSTOMER_DOCTYPE_POLICY.get(doctype)
        if policy is None or not policy.company_scoped:
            raise ErpRequestRefused(operation, f"{doctype} has no approved Company-row response policy")
        company = self._require_company(doctype, operation)
        for index, row in enumerate(cast("list[object]", rows)):
            if not isinstance(row, Mapping):
                raise MalformedResponse(
                    self.service,
                    operation,
                    f"row {index} is not an object with Company attribution",
                )
            row_object = cast("Mapping[str, Any]", row)
            if row_object.get("company") != company:
                raise ErpRequestRefused(
                    operation,
                    f"row {index} is missing company attribution or belongs to another Company",
                )

    def _check_purchase_invoice_match_parameters(
        self, params: Mapping[str, Any], operation: str
    ) -> None:
        """Allow only the exact identity and immutable Company for a complete PI lookup."""
        if set(params) != set(self.ROUTE_PARAMS["match"]):
            raise ErpRequestRefused(
                operation, "complete Purchase Invoice matching takes exactly company, bill_no and supplier"
            )
        if params.get("company") != self._require_company("Purchase Invoice", operation):
            raise ErpRequestRefused(
                operation, "matching Company does not match the immutable customer binding"
            )
        for field in ("bill_no", "supplier"):
            value = params.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ErpRequestRefused(
                    operation, f"complete Purchase Invoice matching requires a non-empty {field} identity"
                )

    def _parse_complete_purchase_invoice_matches(
        self,
        response: Any,
        *,
        company: str,
        bill_no: str,
        supplier: str,
        operation: str,
    ) -> tuple[Mapping[str, Any], ...]:
        """Validate the Site's bounded, Company-bound complete-match attestation."""
        try:
            body = response.json()
        except (ValueError, AttributeError) as exc:
            raise ErpRequestRefused(operation, "the complete-match endpoint returned non-JSON content") from exc
        if not isinstance(body, Mapping) or "message" not in body:
            raise ErpRequestRefused(operation, "the complete-match endpoint omitted the Frappe message envelope")
        message = cast("Mapping[str, Any]", body).get("message")
        required = {
            "contract", "authorized", "company", "identity", "complete",
            "overflow", "match_count", "match_count_lower_bound", "matches",
        }
        if not isinstance(message, Mapping) or set(cast("Mapping[str, Any]", message)) != required:
            raise ErpRequestRefused(operation, "the complete-match response has an unsupported or malformed envelope")
        message = cast("Mapping[str, Any]", message)
        if message.get("contract") != PURCHASE_INVOICE_MATCH_CONTRACT:
            raise ErpRequestRefused(operation, "the Site does not advertise the required complete-match contract")
        if message.get("authorized") is not True:
            raise ErpRequestRefused(operation, "the Site did not attest that the integration principal is authorised")
        if message.get("company") != company:
            raise ErpRequestRefused(operation, "the complete-match capability is bound to a different Company")
        identity = message.get("identity")
        if not isinstance(identity, Mapping) or set(cast("Mapping[str, Any]", identity)) != {"bill_no", "supplier"}:
            raise ErpRequestRefused(operation, "the complete-match response omitted the exact identity")
        identity = cast("Mapping[str, Any]", identity)
        if identity.get("bill_no") != bill_no or identity.get("supplier") != supplier:
            raise ErpRequestRefused(operation, "the complete-match response is bound to a different invoice identity")

        count = message.get("match_count")
        lower_bound = message.get("match_count_lower_bound")
        matches = message.get("matches")
        overflow = message.get("overflow")
        complete = message.get("complete")
        match_rows = cast("list[object]", matches) if isinstance(matches, list) else None
        if (
            match_rows is None
            or len(match_rows) > PURCHASE_INVOICE_MATCH_MAX_ROWS
            or type(overflow) is not bool
            or type(complete) is not bool
        ):
            raise ErpRequestRefused(operation, "the complete-match result has malformed count or overflow evidence")
        if overflow:
            if (
                complete
                or count is not None
                or lower_bound != PURCHASE_INVOICE_MATCH_MAX_ROWS + 1
                or len(match_rows) != PURCHASE_INVOICE_MATCH_MAX_ROWS
            ):
                raise ErpRequestRefused(operation, "the Site's overflow result has inconsistent lower-bound evidence")
            raise ErpRequestRefused(
                operation, f"the complete-match result overflowed the {PURCHASE_INVOICE_MATCH_MAX_ROWS}-row bound"
            )
        if (
            not complete
            or type(count) is not int
            or count != len(match_rows)
            or lower_bound is not None
        ):
            raise ErpRequestRefused(operation, "the Site did not prove that the matching result is complete")

        validated: list[Mapping[str, Any]] = []
        seen: set[str] = set()
        row_fields = {"doctype", "name", "company", "docstatus"}
        for index, row in enumerate(match_rows):
            if not isinstance(row, Mapping) or set(cast("Mapping[str, Any]", row)) != row_fields:
                raise ErpRequestRefused(operation, f"complete-match row {index} is malformed")
            row_object = cast("Mapping[str, Any]", row)
            name = row_object.get("name")
            if row_object.get("doctype") != "Purchase Invoice":
                raise ErpRequestRefused(operation, f"complete-match row {index} has the wrong DocType")
            if not isinstance(name, str) or not name.strip() or name in seen:
                raise ErpRequestRefused(operation, f"complete-match row {index} has an invalid or repeated identity")
            seen.add(name)
            if row_object.get("company") != company:
                raise ErpRequestRefused(operation, f"complete-match row {name!r} is missing or outside the bound Company")
            status = row_object.get("docstatus")
            if type(status) is not int or status not in {0, 1, 2}:
                raise ErpRequestRefused(operation, f"complete-match row {name!r} has malformed lifecycle status")
            validated.append(dict(row_object))
        return tuple(validated)

    def find_purchase_invoice_matches(
        self, *, bill_no: str, supplier: str
    ) -> tuple[Mapping[str, Any], ...]:
        """Return matches only when the customer's Site proves the exact lookup is complete."""
        operation = "complete Purchase Invoice match"
        company = self._require_company("Purchase Invoice", operation)
        params = {"company": company, "bill_no": bill_no, "supplier": supplier}
        self._check_purchase_invoice_match_parameters(params, operation)
        response = self.request(
            "GET",
            f"/api/method/{PURCHASE_INVOICE_MATCH_METHOD}",
            params=params,
            idempotent=True,
            operation=operation,
        )
        return self._parse_complete_purchase_invoice_matches(
            response, company=company, bill_no=bill_no, supplier=supplier, operation=operation
        )

    # -- the atomic ensure capability ------------------------------------
    def _parse_ensure_result(
        self, response: Any, *, company: str, bill_no: str, supplier: str, operation: str
    ) -> "EnsureResult":
        """Validate the Site's versioned ensure envelope and read its explicit outcome.

        The outcome is the Site's statement about the transaction it just committed. The platform
        reports `created` from this field and from nothing else: its own idempotency callback being
        invoked says only that it asked.
        """
        try:
            body = response.json()
        except (ValueError, AttributeError) as exc:
            raise ErpRequestRefused(operation, "the ensure endpoint returned non-JSON content") from exc
        if not isinstance(body, Mapping) or "message" not in body:
            raise ErpRequestRefused(operation, "the ensure endpoint omitted the Frappe message envelope")
        message = cast("Mapping[str, Any]", body).get("message")
        required = {
            "contract", "outcome", "authorized", "authorized_as", "authorized_role",
            "company", "identity", "doctype", "name", "docstatus",
        }
        if not isinstance(message, Mapping) or set(cast("Mapping[str, Any]", message)) != required:
            raise ErpRequestRefused(operation, "the ensure response has an unsupported or malformed envelope")
        message = cast("Mapping[str, Any]", message)
        if message.get("contract") != PURCHASE_INVOICE_ENSURE_CONTRACT:
            raise ErpRequestRefused(operation, "the Site does not advertise the required ensure contract")
        if message.get("authorized") is not True:
            raise ErpRequestRefused(operation, "the Site did not attest that this request was authorised")
        principal = message.get("authorized_as")
        role = message.get("authorized_role")
        if not isinstance(principal, str) or not principal.strip() or not isinstance(role, str) or not role.strip():
            raise ErpRequestRefused(operation, "the ensure response does not name the authority it was granted under")
        if message.get("company") != company:
            raise ErpRequestRefused(operation, "the ensure result is bound to a different Company")
        identity = message.get("identity")
        if not isinstance(identity, Mapping) or set(cast("Mapping[str, Any]", identity)) != {"bill_no", "supplier"}:
            raise ErpRequestRefused(operation, "the ensure response omitted the exact identity")
        identity = cast("Mapping[str, Any]", identity)
        if identity.get("bill_no") != bill_no or identity.get("supplier") != supplier:
            raise ErpRequestRefused(operation, "the ensure response is bound to a different invoice identity")
        outcome = message.get("outcome")
        if outcome not in {"created", "existing"}:
            raise ErpRequestRefused(operation, "the ensure response has no recognised outcome")
        if message.get("doctype") != "Purchase Invoice":
            raise ErpRequestRefused(operation, "the ensure response names a different DocType")
        name = message.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ErpRequestRefused(operation, "the ensure response omitted the Purchase Invoice identity")
        docstatus = message.get("docstatus")
        if type(docstatus) is not int or docstatus != 0:
            raise ErpRequestRefused(operation, "the ensure response does not prove a Draft Purchase Invoice")
        document = {
            "doctype": "Purchase Invoice",
            "name": name,
            "company": company,
            "bill_no": bill_no,
            "supplier": supplier,
            "docstatus": docstatus,
        }
        return EnsureResult(document=document, created=outcome == "created")

    def _parse_capability(self, response: Any, *, operation: str) -> Mapping[str, Any]:
        """Reject a Site unless its runtime, physical schema and backfill all prove readiness."""
        try:
            body = response.json()
        except (ValueError, AttributeError) as exc:
            raise ErpRequestRefused(operation, "the capability endpoint returned non-JSON content") from exc
        message = cast("Mapping[str, Any]", body).get("message") if isinstance(body, Mapping) else None
        required = {
            "contract", "match_contract", "ensure_contract", "identity_doctype", "uniqueness",
            "database", "database_version", "transaction_isolation", "innodb_snapshot_isolation",
            "frappe_version", "doctype_installed", "schema_columns", "identity_primary_key",
            "identity_autoname", "identity_unique_field", "schema_verified", "backfill_patch",
            "backfill_completed", "backfill_coverage_verified", "backfill_invoice_count",
            "backfill_reservation_count", "runtime_hook_expected", "runtime_hook_handlers",
            "runtime_hook_registered", "readiness_errors", "ready", "authorized_as",
        }
        if not isinstance(message, Mapping) or set(cast("Mapping[str, Any]", message)) != required:
            raise ErpRequestRefused(operation, "the capability response has an unsupported or malformed envelope")
        message = cast("Mapping[str, Any]", message)
        if message.get("contract") != PURCHASE_INVOICE_CAPABILITY_CONTRACT:
            raise ErpRequestRefused(operation, "the Site does not advertise the required identity capability contract")
        if message.get("ensure_contract") != PURCHASE_INVOICE_ENSURE_CONTRACT:
            raise ErpRequestRefused(operation, "the Site does not implement the required ensure contract")
        if message.get("match_contract") != PURCHASE_INVOICE_MATCH_CONTRACT:
            raise ErpRequestRefused(operation, "the Site does not implement the required complete-match contract")
        if message.get("identity_doctype") != "Finance Platform Purchase Invoice Identity":
            raise ErpRequestRefused(operation, "the Site does not expose the identity reservation DocType")
        if message.get("uniqueness") != "database primary key of the identity DocType":
            raise ErpRequestRefused(operation, "the Site does not prove database-enforced identity uniqueness")

        def version_tuple(value: Any, label: str) -> tuple[int, int, int]:
            if not isinstance(value, str):
                raise ErpRequestRefused(operation, f"the Site did not report a valid {label}")
            match = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?(?:[-+].+)?", value.strip())
            if match is None:
                raise ErpRequestRefused(operation, f"the Site did not report a valid {label}")
            return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)

        frappe_version = message.get("frappe_version")
        frappe_major = version_tuple(frappe_version, "Frappe version")[0]
        if frappe_major not in {15, 16}:
            raise ErpRequestRefused(operation, f"Frappe {frappe_version!r} is not in the supported v15/v16 range")

        database = message.get("database")
        database_version = version_tuple(message.get("database_version"), "database server version")
        if database != "mariadb":
            raise ErpRequestRefused(
                operation, "ERPNext on Frappe v15/v16 requires the supported MariaDB database; PostgreSQL is not supported"
            )
        minimum = (10, 6, 6) if frappe_major == 15 else (11, 8, 0)
        if database_version < minimum:
            raise ErpRequestRefused(
                operation, f"database version {message.get('database_version')!r} is below the supported minimum"
            )
        isolation = message.get("transaction_isolation")
        if not isinstance(isolation, str) or isolation.strip().replace("-", " ").lower() not in {
            "read uncommitted", "read committed", "repeatable read", "serializable"
        }:
            raise ErpRequestRefused(operation, "the Site did not report a recognized transaction isolation level")

        snapshot_introduced = {
            (10, 6): 18,
            (10, 11): 8,
            (11, 0): 6,
            (11, 1): 5,
            (11, 2): 4,
            (11, 4): 2,
        }
        snapshot_branch = database_version[:2]
        if snapshot_branch in snapshot_introduced:
            snapshot_available = database_version[2] >= snapshot_introduced[snapshot_branch]
        elif database_version >= (11, 6, 2):
            snapshot_available = True
        else:
            raise ErpRequestRefused(
                operation, "the Site's MariaDB release has no verified innodb_snapshot_isolation support status"
            )
        snapshot_isolation = message.get("innodb_snapshot_isolation")
        if snapshot_isolation == "ON":
            raise ErpRequestRefused(
                operation, "innodb_snapshot_isolation=ON is unsupported; winner recovery requires OFF on releases with this variable"
            )
        if snapshot_available and snapshot_isolation != "OFF":
            raise ErpRequestRefused(
                operation, "the Site did not prove innodb_snapshot_isolation=OFF on a release that supports the variable"
            )
        if not snapshot_available and snapshot_isolation != "not_available":
            raise ErpRequestRefused(
                operation, "the Site reported an innodb_snapshot_isolation value on a release without that variable"
            )

        if message.get("doctype_installed") is not True:
            raise ErpRequestRefused(operation, "the reservation DocType is not installed")
        columns = message.get("schema_columns")
        required_columns = {
            "name", "reservation_key", "identity_tuple", "company", "bill_no", "supplier", "purchase_invoice"
        }
        column_names = cast("list[object]", columns) if isinstance(columns, list) else None
        if (
            column_names is None
            or any(not isinstance(column, str) for column in column_names)
            or len(column_names) != len(set(column_names))
            or not required_columns.issubset(column_names)
        ):
            raise ErpRequestRefused(operation, "the reservation table is missing required physical columns")
        if message.get("identity_primary_key") != ["name"]:
            raise ErpRequestRefused(operation, "the reservation table's physical primary key is not name")
        if message.get("identity_autoname") != "field:reservation_key":
            raise ErpRequestRefused(operation, "the reservation DocType does not derive its name from reservation_key")
        if message.get("identity_unique_field") != "reservation_key":
            raise ErpRequestRefused(operation, "the reservation DocType does not declare reservation_key unique")
        if message.get("schema_verified") is not True:
            raise ErpRequestRefused(operation, "the Site has not verified the physical reservation schema")
        if message.get("backfill_patch") != (
            "finance_platform_erpnext.patches.v1_0.backfill_purchase_invoice_identities"
        ) or message.get("backfill_completed") is not True:
            raise ErpRequestRefused(operation, "the Site has not completed the required identity backfill")
        invoice_count = message.get("backfill_invoice_count")
        reservation_count = message.get("backfill_reservation_count")
        if (
            message.get("backfill_coverage_verified") is not True
            or type(invoice_count) is not int
            or invoice_count < 0
            or type(reservation_count) is not int
            or reservation_count < invoice_count
        ):
            raise ErpRequestRefused(
                operation, "the Site has not verified reservation coverage for every current invoice identity"
            )

        hook_handlers = message.get("runtime_hook_handlers")
        handlers = cast("list[object]", hook_handlers) if isinstance(hook_handlers, list) else None
        if (
            message.get("runtime_hook_expected") != PURCHASE_INVOICE_VALIDATE_HOOK
            or message.get("runtime_hook_registered") is not True
            or handlers is None
            or any(not isinstance(item, str) for item in handlers)
            or handlers.count(PURCHASE_INVOICE_VALIDATE_HOOK) != 1
        ):
            raise ErpRequestRefused(
                operation, "the Site's merged runtime Purchase Invoice validate hook is missing or unexpected"
            )
        readiness_errors = message.get("readiness_errors")
        reported_errors = cast("list[object]", readiness_errors) if isinstance(readiness_errors, list) else None
        if (
            reported_errors is None
            or any(not isinstance(item, str) or not item for item in reported_errors)
            or reported_errors
        ):
            raise ErpRequestRefused(operation, "the Site reported identity capability readiness errors")
        if message.get("ready") is not True:
            raise ErpRequestRefused(operation, "the Site did not attest that the complete identity capability is ready")
        principal = message.get("authorized_as")
        if not isinstance(principal, str) or not principal.strip():
            raise ErpRequestRefused(operation, "the capability response did not identify its authorised principal")
        return dict(message)

    def ensure_purchase_invoice_draft(
        self, *, bill_no: str, supplier: str, document: Mapping[str, Any]
    ) -> "EnsureResult":
        """Ask the Site to create or return the Draft Purchase Invoice for one identity, atomically."""
        operation = "ensure Purchase Invoice draft"
        company = self._require_company("Purchase Invoice", operation)
        # The endpoint both matches and creates, so the caller must hold both authorities before the
        # request is sent; the Site checks its own roles again.
        self._authorize_typed_operation("Purchase Invoice", "match")
        self._authorize_typed_operation("Purchase Invoice", "ensure")
        payload = {"company": company, "bill_no": bill_no, "supplier": supplier, "document": dict(document)}
        response = self.request(
            "POST",
            f"/api/method/{PURCHASE_INVOICE_ENSURE_METHOD}",
            json=payload,
            operation=operation,
        )
        return self._parse_ensure_result(
            response, company=company, bill_no=bill_no, supplier=supplier, operation=operation
        )

    def probe_purchase_invoice_ensure_capability(self) -> Mapping[str, Any]:
        """Read the Site's capability answer, so readiness fails closed on a Site that cannot honour it."""
        operation = "Purchase Invoice identity capability"
        self._require_company("Purchase Invoice", operation)
        response = self.request(
            "GET",
            f"/api/method/{PURCHASE_INVOICE_CAPABILITY_METHOD}",
            idempotent=True,
            operation=operation,
        )
        return self._parse_capability(response, operation=operation)

    def probe_purchase_invoice_match_capability(self) -> None:
        """Probe the same complete-match contract with a reserved, non-business identity."""
        self.find_purchase_invoice_matches(
            bill_no="__finance_platform_match_capability_probe__",
            supplier="__finance_platform_match_capability_probe__",
        )

    def _check_precision_parameters(self, params: Mapping[str, Any], operation: str) -> None:
        if set(params) != set(self.ROUTE_PARAMS["precision"]):
            raise ErpRequestRefused(operation, "precision takes exactly company, currency and field")
        if params.get("company") != self._require_company("GL Entry", operation):
            raise ErpRequestRefused(operation, "precision Company does not match the immutable binding")
        if not self.company_currency or str(params.get("currency", "")).strip().upper() != self.company_currency:
            raise ErpRequestRefused(operation, "precision currency does not match the Company's bound currency")
        if params.get("field") not in {"debit", "credit"}:
            raise ErpRequestRefused(operation, "precision field must be debit or credit")

    def request(
        self,
        method: object,
        path: object,
        *,
        params: object = None,
        json: Any | None = None,
        headers: object = _NO_CALLER_HEADERS,
        idempotent: bool = False,
        operation: str | None = None,
        allow_reauth: bool = True,
    ) -> httpx.Response:
        """Enforce routes, authorization, Company scope and document identity before the send.

        The explicit signature does not expose headers or arbitrary transport kwargs. Authentication,
        endpoint identity and generated correlation headers are client-owned.
        """
        label = operation or f"{method} {path}"
        if type(idempotent) is not bool or type(allow_reauth) is not bool:
            raise ErpRequestRefused(label, "retry and re-authentication flags must be booleans")
        if headers is not _NO_CALLER_HEADERS:
            # A caller-supplied header set could override the identity the Site sees. Headers are
            # generated by the adapter; the parameter is accepted only so this override stays a
            # compatible request() and refuses anything a caller tries to pass.
            raise TypeError("request() does not accept caller-supplied headers")
        document_body = cast("Mapping[str, Any]", json) if isinstance(json, Mapping) else None
        verb = method.upper() if isinstance(method, str) else ""
        route = erp_route(verb, path, api_version=self._api_version)
        if route is None:
            raise ErpRequestRefused(label, "path is not a canonical route supported by this customer client")
        canonical_path = _canonical_erp_path(route, api_version=self._api_version)
        supplied: dict[str, Any] = {}
        if params is not None:
            if not isinstance(params, Mapping):
                raise ErpRequestRefused(label, "query parameters must be a mapping")
            seen: set[str] = set()
            for key, value in cast("Mapping[object, object]", params).items():
                if not isinstance(key, str) or not key:
                    raise ErpRequestRefused(label, "query parameter names must be non-empty strings")
                folded = key.casefold()
                if folded in seen:
                    raise ErpRequestRefused(label, f"duplicate or differently-cased parameter {key!r}")
                seen.add(folded)
                supplied[key] = value

        if route.operation == "list" and (set(supplied) == set(PROBE_PARAMS) or operation == f"probe {route.doctype}"):
            route = ErpRoute("probe", route.doctype)
            label = f"probe {route.doctype}"
            self._check_probe_shape(supplied, label)
        elif route.operation == "list" and route.doctype == "GL Entry" and self._is_one_name_row_request(supplied):
            route = ErpRoute("probe", route.doctype)
            label = f"probe {route.doctype}"
            unknown = set(supplied) - self.ROUTE_PARAMS["list"]
            if unknown:
                raise ErpRequestRefused(label, f"unapproved GL probe parameters: {sorted(unknown)}")
        else:
            unknown = set(supplied) - self.ROUTE_PARAMS[route.operation]
            if unknown:
                raise ErpRequestRefused(label, f"unapproved query parameters: {sorted(unknown)}")

        if route.operation in {"list", "count", "probe"}:
            _check_json_list(supplied.get("filters"), "filters", label)
        if route.operation == "list":
            _check_json_list(supplied.get("fields"), "fields", label)
        if route.operation in {"list", "get", "count", "precision", "probe", "match", "capability"} and json is not None:
            raise ErpRequestRefused(label, "read routes do not accept JSON request bodies")
        # v1 is a reference-only compatibility contract. Caller document values are discarded.
        if route.operation == "submit" and self._api_version == "v1":
            if (
                document_body is None
                or set(document_body) != {"doc"}
                or not isinstance(document_body.get("doc"), Mapping)
            ):
                raise ErpRequestRefused(label, "v1 submit requires exactly a doc object")
            reference = cast("Mapping[str, Any]", document_body["doc"])
            doctype, name = reference.get("doctype"), reference.get("name")
            if not isinstance(doctype, str) or not doctype.strip() or not isinstance(name, str) or not name.strip():
                raise ErpRequestRefused(label, "v1 submit needs explicit doctype and name")
            self._policy_for(doctype, "submit")
            if "company" in reference and reference["company"] != self.company:
                raise ErpRequestRefused(label, "v1 submit Company conflicts with the immutable binding")
            route = ErpRoute("submit", doctype, name)
            label = f"submit {doctype}"
        elif route.operation == "submit":
            if json not in (None, {}):
                raise ErpRequestRefused(label, "v2 submit does not accept a caller document object")
            self._policy_for(route.doctype, "submit")

        policy_doctype = "GL Entry" if route.operation == "precision" else route.doctype
        policy, _authority = self._policy_for(policy_doctype, route.operation)
        required = self._operation_for(route)
        if required is None:
            raise ErpRequestRefused(label, "this client has SUBMIT_OPERATION=None; direct submit is disabled")
        self._authorize(required)
        if route.operation == "precision":
            self._check_precision_parameters(supplied, label)
        if route.operation == "match":
            self._check_purchase_invoice_match_parameters(supplied, label)

        scoped = policy.company_scoped
        if scoped and route.operation in {
            "list", "count", "probe", "get", "create", "update", "submit", "match", "ensure", "capability"
        }:
            self._require_company(route.doctype, label)
        if scoped and route.operation in {"list", "count", "probe"}:
            self._company_filters(supplied, doctype=route.doctype, operation=label)
            if route.operation == "list":
                self._include_company_field(supplied, label)

        outbound_json: object = cast("object", json)
        response_check = policy.response_checks.get(route.operation)
        if route.operation in {"create", "update"} and scoped:
            if document_body is None:
                raise ErpRequestRefused(label, "Company-scoped writes require a document object")
            if "doctype" in document_body and document_body.get("doctype") != route.doctype:
                raise ErpRequestRefused(label, "the document body DocType cannot override the route DocType")
            if response_check in {"draft_document_company", "owned_draft_update"}:
                self._reject_caller_docstatus(json, label)
        if response_check == "atomic_ensure_result":
            if document_body is None or set(document_body) != {"company", "bill_no", "supplier", "document"}:
                raise ErpRequestRefused(
                    label, "the ensure request carries exactly company, bill_no, supplier and document"
                )
            if document_body.get("company") != self.company:
                raise ErpRequestRefused(label, "the ensure request Company does not match the immutable binding")
            for field in ("bill_no", "supplier"):
                value = document_body.get(field)
                if not isinstance(value, str) or not value.strip():
                    raise ErpRequestRefused(label, f"the ensure request needs a non-empty {field}")
            if not isinstance(document_body.get("document"), Mapping):
                raise ErpRequestRefused(label, "the ensure request document must be an object")
        if response_check == "draft_document_company":
            if document_body is None or document_body.get("company") != self.company:
                raise ErpRequestRefused(label, "Company-scoped create requires explicit matching Company")
        if (
            route.operation == "update"
            and scoped
            and document_body is not None
            and "company" in document_body
            and document_body.get("company") != self.company
        ):
            raise ErpRequestRefused(label, "update cannot assign another Company")
        if response_check == "owned_draft_update":
            current = self.get_document(route.doctype, route.name)
            self._check_document_identity(current, doctype=route.doctype, name=route.name, operation=label)
            self._check_draft_docstatus(current, label)
        if response_check == "owned_submit":
            current = self.get_document(route.doctype, route.name)
            self._check_document_identity(current, doctype=route.doctype, name=route.name, operation=label)
            outbound_json = {"doc": dict(current)} if self._api_version == "v1" else {}

        safe_read = route.operation in {"list", "get", "count", "precision", "probe", "match", "capability"}
        response = super().request(
            verb, canonical_path, params=supplied or None, json=outbound_json,
            idempotent=bool(idempotent and safe_read), operation=operation, allow_reauth=allow_reauth,
        )
        if response_check in {
            "draft_document_company", "document_identity_company", "owned_update", "owned_draft_update"
        }:
            try:
                document = self._response_document(response, label)
                self._check_document_company(document, doctype=route.doctype, operation=label)
                if response_check in {"document_identity_company", "owned_update", "owned_draft_update"}:
                    self._check_document_identity(document, doctype=route.doctype, name=route.name, operation=label)
                if response_check in {"draft_document_company", "owned_draft_update"}:
                    self._check_draft_docstatus(document, label)
            except ErpRequestRefused as exc:
                # super().request() has returned a successful HTTP response. For create, the Site
                # may already have committed the Purchase Invoice, so a response we cannot prove
                # is an ambiguous write, not a permanent no-write refusal. Other routes retain their
                # existing response-validation classification.
                if route.operation != "create" or response_check != "draft_document_company":
                    raise
                raise TransientError(
                    self.service,
                    f"create {route.doctype} response validation",
                    f"the remote create may have completed but its successful HTTP response failed validation ({exc})",
                ) from exc
        elif response_check == "company_rows":
            self._check_company_list(response, doctype=route.doctype, operation=label)
        elif response_check == "atomic_ensure_result":
            try:
                self._parse_ensure_result(
                    response,
                    company=self.company or "",
                    bill_no=str((document_body or {}).get("bill_no", "")),
                    supplier=str((document_body or {}).get("supplier", "")),
                    operation=label,
                )
            except ErpRequestRefused as exc:
                # The POST has been sent and a successful HTTP response came back. If its body cannot
                # prove the outcome, the Site may have created the invoice: that is ambiguous.
                raise TransientError(
                    self.service,
                    f"ensure {route.doctype} response validation",
                    f"the Site may have created the Purchase Invoice but its response could not be "
                    f"validated ({exc})",
                ) from exc
        elif response_check == "capability_contract":
            self._parse_capability(response, operation=label)
        elif response_check == "complete_purchase_invoice_match":
            self._parse_complete_purchase_invoice_matches(
                response,
                company=str(supplied.get("company", "")),
                bill_no=str(supplied.get("bill_no", "")),
                supplier=str(supplied.get("supplier", "")),
                operation=label,
            )
        return response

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
            rows: list[Mapping[str, Any]] = list(
                super().find_documents(
                    doctype,
                    filters,
                    fields=fields,
                    limit=limit,
                    limit_start=limit_start,
                    order_by=order_by,
                )
            )
            policy = CUSTOMER_DOCTYPE_POLICY.get(doctype)
            if policy is not None and policy.company_scoped and (
                fields is None or "company" not in fields
            ):
                # The boundary's Company column is internal unless the typed caller asked for it.
                rows[:] = [{key: value for key, value in row.items() if key != "company"} for row in rows]
            return rows
        except ErpRequestRefused as exc:
            if doctype == "GL Entry":
                raise GLResultIncomplete(
                    f"the GL Entry Company isolation check failed: {exc.message}"
                ) from exc
            raise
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
                collected.append(dict(row))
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
        self._authorize(self.GL_READ_OPERATION)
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
            cast("Mapping[str, Any]", body)["message"],
            company=company,
            currency=currency,
            field_name=field_name,
        )

    # -- idempotent draft creation ---------------------------------------
    def ensure_draft(
        self,
        doctype: str,
        document: object,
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

        if doctype != "Purchase Invoice":
            raise ErpRequestRefused(
                f"ensure draft {doctype}",
                "complete business-identity matching is enabled only for Purchase Invoice",
            )
        # Preserve the existing authorization-first boundary: an ungranted caller is refused before
        # inspecting whether this client has a usable Company binding.
        self._authorize_typed_operation(doctype, "match")
        company = self._require_company(doctype, f"ensure draft {doctype}")
        if not isinstance(document, Mapping):
            raise ErpRequestRefused(f"ensure draft {doctype}", "the draft payload must be a document object")
        document = cast("Mapping[str, Any]", document)

        identity_filters: dict[str, str] = {}
        for condition in match_filters:
            if not isinstance(condition, (list, tuple)) or len(condition) != 3:
                raise ErpRequestRefused(
                    f"ensure draft {doctype}", "matching filters must be flat three-part equality conditions"
                )
            field_name, operator, value = condition
            if not isinstance(field_name, str) or not isinstance(operator, str):
                raise ErpRequestRefused(
                    f"ensure draft {doctype}", "matching filter field and operator must be strings"
                )
            if field_name not in {"bill_no", "supplier", "company"} or operator != "=":
                raise ErpRequestRefused(
                    f"ensure draft {doctype}", "matching filters may contain only bill_no, supplier and Company equality"
                )
            if field_name in identity_filters:
                raise ErpRequestRefused(f"ensure draft {doctype}", f"duplicate {field_name} matching filter")
            if not isinstance(value, str) or not value.strip():
                raise ErpRequestRefused(f"ensure draft {doctype}", f"{field_name} matching identity must be non-empty")
            identity_filters[field_name] = value

        if "company" in identity_filters and identity_filters["company"] != company:
            raise ErpRequestRefused(
                f"ensure draft {doctype}", "matching Company conflicts with the immutable Company binding"
            )
        bill_no = identity_filters.get("bill_no", document.get("bill_no"))
        supplier = identity_filters.get("supplier", document.get("supplier"))
        if not isinstance(bill_no, str) or not bill_no.strip():
            raise ErpRequestRefused(f"ensure draft {doctype}", "supplier invoice number is required for complete matching")
        if not isinstance(supplier, str) or not supplier.strip():
            raise ErpRequestRefused(f"ensure draft {doctype}", "supplier reference is required for complete matching")
        if document.get("bill_no") != bill_no or document.get("supplier") != supplier:
            raise ErpRequestRefused(
                f"ensure draft {doctype}", "matching identity must equal the approved draft payload identity"
            )
        if document.get("company") != company:
            raise ErpRequestRefused(
                f"ensure draft {doctype}", "draft payload Company does not match the immutable Company binding"
            )
        match_filters = [
            ["bill_no", "=", bill_no],
            ["supplier", "=", supplier],
            ["company", "=", company],
        ]

        # A normal Frappe List result is permission-filtered and cannot establish completeness.
        # Only the versioned Site-side contract below can authorise adoption or a new create.
        adopted_documents: dict[str, Mapping[str, Any]] = {}

        def find_existing() -> str | None:
            try:
                existing = self.find_purchase_invoice_matches(bill_no=bill_no, supplier=supplier)
                if not existing:
                    return None
                if len(existing) > 1:
                    raise ErpRequestRefused(
                        f"adopt existing {doctype}",
                        f"multiple matching {doctype} documents were found; refusing ambiguous adoption",
                    )

                row = next(iter(existing), None)
                if row is None:
                    return None
                name = row.get("name")
                if not isinstance(name, str) or not name.strip():
                    raise ErpRequestRefused(
                        f"adopt existing {doctype}",
                        f"the matching {doctype} has no valid document identity",
                    )
                if row.get("docstatus") != 0 or type(row.get("docstatus")) is not int:
                    raise ErpRequestRefused(
                        f"adopt existing {doctype}",
                        f"matching {doctype} {name!r} exists but is not explicitly Draft; "
                        "refusing adoption and duplicate creation",
                    )

                # A complete Site-side lookup proves the candidate set. The selected Draft is
                # still re-read through this same authorised customer client before adoption.
                current = self.get_document(doctype, name)
                self._check_document_identity(
                    current, doctype=doctype, name=name, operation=f"adopt existing {doctype}"
                )
                self._check_draft_docstatus(current, f"adopt existing {doctype}")
                self._check_purchase_invoice_business_identity(
                    current,
                    expected_bill_no=bill_no,
                    expected_supplier=supplier,
                    operation=f"adopt existing {doctype}",
                )
                adopted_documents[name] = dict(current)
                log.info("reusing existing draft", extra={"doctype": doctype, "document": name})
                return name
            except ErpRequestRefused:
                raise
            except Exception as exc:  # noqa: BLE001 - a failed or unauthorised pre-read cannot allow create
                raise ErpRequestRefused(
                    f"match existing {doctype}",
                    f"complete matching could not be established; refusing create ({type(exc).__name__})",
                ) from exc

        created: dict[str, Any] = {}
        #: What the Site said about the create: it created the invoice, or it returned one that
        #: already owned the identity. The platform reports `created` from this, never from the fact
        #: that its own writer invoked the callback.
        site_outcome: dict[str, bool] = {}

        def create() -> str:
            try:
                ensured = self.ensure_purchase_invoice_draft(
                    bill_no=bill_no, supplier=supplier, document=document
                )
                created_document = ensured.document
            except AuthorizationError as exc:
                # Authorization is checked before the Site request is transmitted. Keep that
                # permanent pre-send refusal out of the writer's generic ambiguous-error path.
                raise ErpRequestRefused(
                    f"create {doctype}",
                    f"create authorization was refused before the request was sent ({exc})",
                ) from exc
            try:
                name = created_document.get("name")
                if not isinstance(name, str) or not name.strip():
                    raise ErpRequestRefused(
                        f"create {doctype}", "the Site create response omitted a valid document identity"
                    )
                self._check_document_identity(
                    created_document, doctype=doctype, name=name, operation=f"create {doctype}"
                )
                self._check_draft_docstatus(created_document, f"create {doctype}")
                self._check_purchase_invoice_business_identity(
                    created_document,
                    expected_bill_no=bill_no,
                    expected_supplier=supplier,
                    operation=f"create {doctype}",
                )
            except ErpRequestRefused as exc:
                # The POST has already been sent. A response that cannot prove the created
                # document's identity is an ambiguous remote outcome, never a retryable no-write.
                raise TransientError(
                    self.service,
                    f"create {doctype} response validation",
                    f"the remote create may have completed but its response failed identity validation ({exc})",
                ) from exc
            site_outcome["created"] = ensured.created
            created.update(created_document)
            return name

        try:
            result = self._writer.write(
                key=key,
                operation=f"erpnext.ensure_draft.{doctype}",
                payload=dict(document),
                create=create,
                find_existing=find_existing,
                reconcile=lambda: find_existing(),
            )
        except ErpRequestRefused as exc:
            # A rejected adoption must not leave this newly claimed key looking in-progress.
            # Existing/uncertain records are untouched because fail() only transitions PENDING.
            try:
                self._writer.store.fail(key, detail=str(exc))
            except Exception:
                log.exception("could not settle a refused ERPNext draft adoption")
            raise

        if result.created and created:
            # The Site decided the outcome inside its own transaction. A concurrent actor may have won
            # the identity between the platform's pre-read and its write, in which case the Site
            # returned that invoice and this call did not create one.
            return DraftResult(document=created, created=site_outcome.get("created", False))

        adopted = adopted_documents.get(result.remote_ref)
        if adopted is None:
            # A previously completed idempotency record still needs a fresh lifecycle check.
            adopted = self.get_document(doctype, result.remote_ref)
            self._check_document_identity(
                adopted,
                doctype=doctype,
                name=result.remote_ref,
                operation=f"reuse recorded {doctype} draft",
            )
            self._check_draft_docstatus(adopted, f"reuse recorded {doctype} draft")
            self._check_purchase_invoice_business_identity(
                adopted,
                expected_bill_no=bill_no,
                expected_supplier=supplier,
                operation=f"reuse recorded {doctype} draft",
            )
        return DraftResult(document=dict(adopted), created=False)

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
            tuple(entries),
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
