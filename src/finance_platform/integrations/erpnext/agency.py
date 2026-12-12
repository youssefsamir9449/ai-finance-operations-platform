"""The agency's own ERPNext operations: quotations, projects, tasks, timesheets, invoices, payments.

This is the agency as a business, not a customer's books. It talks to the **agency's** Frappe Site
through the same shared client as CRM, because they are the same Site, and it holds the agency's
legal Company so a caller cannot silently post into the wrong one.

Three boundaries are enforced here rather than documented and hoped for:

* **Company.** The Company on this adapter is the authoritative one. A caller may leave it out; a
  caller may not supply a different one, and the refusal happens before any request is built. The
  project pre-read is scoped by Company as well as name, so a project that belongs to another Company
  can never be mistaken for the agency's.
* **Authorization.** Every method authorizes its platform operation (`agency_erpnext.read_document`
  or `agency_erpnext.create_draft`) against an `AgencyAuthorizer` before it builds a request. The
  adapter is constructed with the agency's own Site, Company and internal actor, and binds that
  boundary onto its transport, so there is no second path that writes without it.
* **The transport is one choke point.** `_AgencySiteClient.request()` is the only place a request is
  sent, and it decides the route, the DocType, the Company filter, the parameters it accepts, the
  Company on a written document and the Company on every returned record. It does not depend on who
  is calling, so reaching the client directly grants nothing. `AgencySiteTransport` is the facade the
  rest of the platform holds, and it has no `request` and no submit at all.
* **Idempotency.** Every create goes through the durable `IdempotentWriter`: one stable key, one
  payload fingerprint, one stored remote reference. Query-before-create is kept as an adoption step,
  never as the guarantee.

Everything here creates drafts. Nothing submits: the transport this adapter requires has no submit
operation at all (`AgencySiteTransport.SUBMIT_OPERATION = None`), so submission is absent rather than
merely unauthorised. Field requirements come from the pinned DocTypes, and a value the platform
cannot know (a naming series, a price list, a debit account) is supplied by the caller and refused
when missing, never invented.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from urllib.parse import unquote

from finance_platform.domain.idempotency import (
    IdempotentWriter,
    IdempotencyStore,
    IdempotencyStoreUnavailable,
    WriteResult,
)
from finance_platform.integrations.base import PermanentError
from finance_platform.integrations.frappe.client import (
    FrappeClient,
    ResourceRoute,
    _json,
    _normalise_url,
    resource_route,
)
from finance_platform.security.authorization import (
    AgencyAuthorizer,
    AgencyContext,
    DenyAllAuthorizer,
    OperationAuthorizer,
)
from finance_platform.security.context import ActorContext

CUSTOMER = "Customer"
QUOTATION = "Quotation"
PROJECT = "Project"
TASK = "Task"
TIMESHEET = "Timesheet"
SALES_INVOICE = "Sales Invoice"
PAYMENT_ENTRY = "Payment Entry"

#: The DocTypes the agency operations need. A Site missing one is not ready for them.
AGENCY_REQUIRED_DOCTYPES: tuple[str, ...] = (
    CUSTOMER,
    QUOTATION,
    PROJECT,
    TASK,
    TIMESHEET,
    SALES_INVOICE,
    PAYMENT_ENTRY,
)

#: The custom field the platform uses to make an uncertain create reconcilable on the remote side.
#: It is not part of stock ERPNext: docs/integrations/erpnext.md states the prerequisite, and
#: `supports_field` is the check. Without it an ambiguous create is recorded as uncertain and is not
#: retried, because nothing could tell a retry from a duplicate.
AGENCY_OPERATION_KEY_FIELD = "platform_operation_key"

CUSTOMER_TYPES = ("Company", "Individual")
PAYMENT_TYPES = ("Receive", "Pay", "Internal Transfer")

AGENCY_READ_OPERATION = "agency_erpnext.read_document"
AGENCY_WRITE_OPERATION = "agency_erpnext.create_draft"


class AgencyRequestRefused(PermanentError):
    """The call was refused before any request: the input cannot be sent honestly."""

    def __init__(self, operation: str, message: str) -> None:
        super().__init__("agency_erpnext", operation, message)


#: The query parameters each agency route may carry. It is this client's own policy on purpose: a
#: parameter added for another boundary must never widen what the agency transport will send.
AGENCY_ROUTE_PARAMS: dict[str, frozenset[str]] = {
    "list": frozenset({"filters", "fields", "limit_page_length", "limit_start", "order_by"}),
    "count": frozenset({"filters"}),
    "get": frozenset(),
    "create": frozenset(),
    "update": frozenset(),
}


#: DocTypes whose records belong to one Company on the agency Site. A write to one of these through
#: the agency transport must name the agency's own Company, whoever the caller is.
AGENCY_COMPANY_SCOPED_DOCTYPES: frozenset[str] = frozenset(
    {QUOTATION, PROJECT, TIMESHEET, SALES_INVOICE, PAYMENT_ENTRY}
)


class _AgencySiteClient(FrappeClient):
    """The one object that may send a request for the agency Site. Private to this module.

    The Company, DocType and route rules are enforced here, in `request()` - the single point every
    call passes through, whether it came from a typed method or from a caller who reached this object
    directly. Nothing about that enforcement depends on who is calling, on a flag, or on a naming
    convention: a request either satisfies the boundary or it is refused before it is sent.
    """

    service = "agency_frappe"
    READ_OPERATION = AGENCY_READ_OPERATION
    WRITE_OPERATION = AGENCY_WRITE_OPERATION
    GL_READ_OPERATION = AGENCY_READ_OPERATION
    SUBMIT_OPERATION = None
    ALLOWED_DOCTYPES = AGENCY_REQUIRED_DOCTYPES
    COMPANY_SCOPED_DOCTYPES = AGENCY_COMPANY_SCOPED_DOCTYPES

    #: The query parameters each route may carry. Anything else - `or_filters`, a second filter
    #: dialect, a field list on a single read - is refused rather than forwarded to the Site.
    ALLOWED_PARAMS = AGENCY_ROUTE_PARAMS

    @property
    def company(self) -> str:
        """The Company this client may act for, from the authority it was composed with."""
        return str(getattr(self._authorizer, "company", "") or "")

    def ensure_authorizer(self, authorizer, *, allow_same_authority: bool = True) -> None:  # type: ignore[no-untyped-def]
        """Only an agency boundary may drive the agency Site's client.

        `DenyAllAuthorizer` is allowed because it is the unbound state: it authorizes nothing, so
        binding it cannot widen what this client may do.
        """
        if not isinstance(authorizer, (AgencyAuthorizer, DenyAllAuthorizer)):
            raise AgencyRequestRefused(
                "bind authorizer",
                "this client belongs to the agency Site; a non-agency authorization boundary "
                "cannot be bound to it",
            )
        super().ensure_authorizer(authorizer, allow_same_authority=allow_same_authority)

    # -- the boundary, at the one point every request passes --------------
    def _check_doctype(self, doctype: str, operation: str) -> None:
        if doctype not in self.ALLOWED_DOCTYPES:
            raise AgencyRequestRefused(
                operation,
                f"{doctype!r} is not one of the agency DocTypes this transport may touch",
            )

    def _route(self, method: str, path: str) -> ResourceRoute:
        """What this request would do, or a refusal. The path is parsed, never pattern-matched loosely."""
        parsed = resource_route(method, path)
        if parsed is None:
            raise AgencyRequestRefused(
                f"{method} {path}",
                "the agency transport reaches only the agency DocTypes' resource routes and their "
                "v2 count: no RPC, no submit route, and no other DocType",
            )
        return parsed

    def _check_update_ownership(self, doctype: str, name: str, operation: str) -> None:
        """Establish the target document's Company before an update is sent.

        A Company field left out of an update payload is a field the update does not change; it says
        nothing about which Company the document on the Site belongs to. So the document is read
        first, through the same authorized, Company-checked path, and a document belonging to another
        Company - or naming none - is refused before the PUT.

        This is a precondition check, not a lock. Frappe's REST surface offers no conditional update
        on a field value, so a Company change between this read and the PUT is not prevented here;
        that residual is stated in the docs, and the controls that close it are the Site's own role
        permissions (Gate A18, unverified) and the network policy in front of it. The response is
        checked again after the update, so an update that lands on a foreign document is not reported
        as a success.
        """
        if not name:
            raise AgencyRequestRefused(operation, "an update must name the document it updates")
        # `get_document` authorizes, reads through this same choke point and refuses a record that
        # belongs to another Company or names none. A missing document raises from the Site, which is
        # also a refusal before the PUT.
        self.get_document(doctype, name)

    def _scoped_filters(self, filters, operation: str):  # type: ignore[no-untyped-def]
        """The caller's filters plus the agency Company, never a caller's Company.

        A caller that already names a Company is checked rather than trusted: a filter for another
        Company, or a filter that would loosen the result, is refused before the request is built.
        """
        company = self.company
        if not company:
            raise AgencyRequestRefused(
                operation, "this transport has no agency Company bound to it"
            )
        conditions = list(filters or [])
        for condition in conditions:
            if not isinstance(condition, (list, tuple)) or len(condition) < 3:
                raise AgencyRequestRefused(operation, f"{condition!r} is not a filter condition")
            fieldname, operator, value = condition[0], condition[1], condition[2]
            if str(fieldname) != "company":
                continue
            if str(operator) != "=" or str(value) != company:
                raise AgencyRequestRefused(
                    operation,
                    f"a Company filter of {value!r} ({operator}) would read beyond the agency's "
                    f"Company {company!r}",
                )
        if any(str(condition[0]) == "company" for condition in conditions):
            return conditions
        return [*conditions, ["company", "=", company]]

    def _check_written_company(self, doctype: str, document, operation: str) -> None:  # type: ignore[no-untyped-def]
        if doctype not in self.COMPANY_SCOPED_DOCTYPES:
            return
        company = self.company
        if not company:
            raise AgencyRequestRefused(
                operation,
                "this transport has no agency Company bound to it, so a Company-scoped record "
                "cannot be written",
            )
        supplied = str((document or {}).get("company") or "").strip()
        if supplied != company:
            raise AgencyRequestRefused(
                operation,
                f"a {doctype} written through the agency transport must belong to the agency's "
                f"Company {company!r}, not {supplied or 'no Company'!r}",
            )

    def _check_record_company(self, doctype: str, document, operation: str) -> None:  # type: ignore[no-untyped-def]
        if doctype not in self.COMPANY_SCOPED_DOCTYPES:
            return
        company = self.company
        if not company:
            raise AgencyRequestRefused(
                operation, "this transport has no agency Company bound to it"
            )
        supplied = str((document or {}).get("company") or "").strip()
        if supplied != company:
            raise AgencyRequestRefused(
                operation,
                f"a {doctype} read through the agency transport must belong to the agency's "
                f"Company {company!r}, not {supplied or 'no Company'!r}",
            )

    def _check_answer(self, route: str, doctype: str, response, operation: str) -> None:  # type: ignore[no-untyped-def]
        """A filter is what was asked for; the answer is what was received. Check the answer."""
        if doctype not in self.COMPANY_SCOPED_DOCTYPES:
            return
        try:
            body = response.json()
        except ValueError:
            # Not JSON: the typed method's envelope validation refuses it, so there is no row to
            # attribute here and nothing is returned to a caller.
            return
        data = body.get("data") if isinstance(body, Mapping) else None
        if route in {"get", "create", "update"}:
            # A written document whose answer names another Company is not the document this
            # transport is allowed to have written, so it is refused rather than reported as a
            # successful, verified update.
            self._check_record_company(doctype, data, operation)
            return
        if route == "list" and isinstance(data, list):
            for row in data:
                self._check_record_company(doctype, row, operation)

    def request(self, method, path, *, params=None, json=None, **kw):  # type: ignore[no-untyped-def]
        """Send one request for the agency Site, or refuse it.

        This is the choke point, and it is the whole boundary: the route, the DocType, the Company
        filter, the fields needed to attribute the answer, the Company on a written document and the
        Company on every returned record are all decided here, before and after the single call to
        the framework's client. There is no flag to set and no window to open, so reaching this
        method directly grants nothing that the typed methods do not.
        """
        route = self._route(method, path)
        doctype = route.doctype
        operation = f"{route.operation} {doctype}"
        # Authorization first, at the boundary. The typed methods authorize too; this is the same
        # authority checked again where the request is actually built, so a caller who reaches this
        # method directly cannot send anything the typed methods would not.
        self.authorize_route(route)
        self._check_doctype(doctype, operation)
        scoped_params = dict(params or {})
        unknown = set(scoped_params) - self.ALLOWED_PARAMS[route.operation]
        if unknown:
            raise AgencyRequestRefused(
                operation,
                f"the agency transport does not send {sorted(unknown)}: a parameter it does not "
                "understand is one it cannot keep inside the agency's Company",
            )
        scoped = doctype in self.COMPANY_SCOPED_DOCTYPES
        if scoped:
            if not self.company:
                raise AgencyRequestRefused(
                    operation, "this transport has no agency Company bound to it"
                )
            if route.operation in {"list", "count"}:
                filters = _load_json_param(scoped_params.get("filters"), "filters", operation)
                scoped_params["filters"] = _json(self._scoped_filters(filters, operation))
                if route.operation == "list":
                    fields = _load_json_param(scoped_params.get("fields"), "fields", operation)
                    if fields is not None and "company" not in fields:
                        scoped_params["fields"] = _json([*fields, "company"])
            elif route.operation == "create":
                self._check_written_company(doctype, json, operation)
            elif route.operation == "update":
                # A payload that names another Company is refused outright, and a payload that leaves
                # `company` out proves nothing: the document's own Company is established first.
                if isinstance(json, Mapping) and "company" in json:
                    self._check_written_company(doctype, json, operation)
                self._check_update_ownership(doctype, route.name, operation)
        response = super().request(
            method, path, params=scoped_params or None, json=json, **kw
        )
        if scoped and route.operation in {"get", "list", "create", "update"}:
            self._check_answer(route.operation, doctype, response, operation)
        return response

    # -- reads ------------------------------------------------------------
    def find_documents(self, doctype, filters, *, fields=None, **kw):  # type: ignore[no-untyped-def]
        """A list read. The Company filter is added by `request()`; the field is not the caller's."""
        rows = super().find_documents(doctype, filters, fields=fields, **kw)
        if doctype in self.COMPANY_SCOPED_DOCTYPES and fields is not None and "company" not in fields:
            # `request()` added `company` so each row could be attributed; a caller that did not ask
            # for it does not receive it.
            rows = [{k: v for k, v in row.items() if k != "company"} for row in rows]
        return rows


class AgencySiteTransport:
    """The agency Site transport, as the rest of the platform holds it.

    It is a facade over one private client, and its supported API is only the validated operations:
    there is no `request`, no submit and no way to open a privileged window on it. The boundary
    itself lives in the client's `request()`, so a caller who reaches that client anyway still gets
    the Company filter, the record check and the route check - there is nothing to skip.

    What this cannot do is stop code that deliberately reaches into another object's internals: in one
    Python process, `HttpAdapter.request` or the underlying `httpx.Client` can be reached by
    reflection, and no naming convention changes that. The boundary that holds outside this process is
    the agency Site credential's own role permissions (Gate A18) and the network policy in front of
    it, which is why neither is treated as optional.
    """

    service = "agency_frappe"
    READ_OPERATION = AGENCY_READ_OPERATION
    WRITE_OPERATION = AGENCY_WRITE_OPERATION
    GL_READ_OPERATION = AGENCY_READ_OPERATION
    SUBMIT_OPERATION = None
    ALLOWED_DOCTYPES = AGENCY_REQUIRED_DOCTYPES
    COMPANY_SCOPED_DOCTYPES = AGENCY_COMPANY_SCOPED_DOCTYPES

    def __init__(self, *args: Any, **kw: Any) -> None:
        self.__site = _AgencySiteClient(*args, **kw)

    # -- what a holder may see -------------------------------------------
    @property
    def base_url(self) -> str:
        return self.__site.base_url

    @property
    def authorizer(self):  # type: ignore[no-untyped-def]
        return self.__site.authorizer

    @property
    def boundary(self):  # type: ignore[no-untyped-def]
        return self.__site.boundary

    @property
    def company(self) -> str:
        return self.__site.company

    def ensure_authorizer(self, authorizer, *, allow_same_authority: bool = True) -> None:  # type: ignore[no-untyped-def]
        self.__site.ensure_authorizer(authorizer, allow_same_authority=allow_same_authority)

    def bind_authorizer(self, authorizer) -> None:  # type: ignore[no-untyped-def]
        self.__site.bind_authorizer(authorizer)

    def close(self) -> None:
        self.__site.close()

    # -- the operations it exists for ------------------------------------
    def get_document(self, doctype: str, name: str) -> dict[str, Any]:
        return self.__site.get_document(doctype, name)

    def find_documents(self, doctype, filters, *, fields=None, **kw):  # type: ignore[no-untyped-def]
        return self.__site.find_documents(doctype, filters, fields=fields, **kw)

    def count_documents(self, doctype: str, filters) -> int:  # type: ignore[no-untyped-def]
        return self.__site.count_documents(doctype, filters)

    def create_document(self, doctype: str, document) -> dict[str, Any]:  # type: ignore[no-untyped-def]
        return self.__site.create_document(doctype, document)

    def update_document(self, doctype: str, name: str, document) -> dict[str, Any]:  # type: ignore[no-untyped-def]
        return self.__site.update_document(doctype, name, document)

    def doctype_available(self, doctype: str) -> bool:
        return self.__site.doctype_available(doctype)

    def supports_field(self, doctype: str, fieldname: str) -> bool:
        return self.__site.supports_field(doctype, fieldname)


def _load_json_param(raw, label: str, operation: str):  # type: ignore[no-untyped-def]
    """A JSON-encoded list parameter, or a refusal. A shape the boundary cannot read is not sent."""
    if raw is None:
        return None
    value = raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise AgencyRequestRefused(
                operation, f"the {label} parameter is not valid JSON: {exc}"
            ) from exc
    if not isinstance(value, (list, tuple)):
        raise AgencyRequestRefused(
            operation, f"the {label} parameter must be a list, not {type(value).__name__}"
        )
    return list(value)


@dataclass(frozen=True)
class AgencyRecord:
    """A record this module created or found, identified the way ERPNext identifies it."""

    doctype: str
    name: str
    created: bool


def _text(value: object, label: str, operation: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AgencyRequestRefused(operation, f"{label} is required and must be non-empty text")
    return value.strip()


def _rows(rows: Sequence[Mapping[str, Any]] | None, label: str, operation: str) -> list[dict]:
    if not rows:
        raise AgencyRequestRefused(operation, f"{label} must contain at least one row")
    out: list[dict] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise AgencyRequestRefused(operation, f"{label}[{index}] is not an object")
        out.append(dict(row))
    return out


class AgencyErpNext:
    """Typed agency operations over one transport bound to the agency's Site and Company."""

    def __init__(
        self,
        transport: FrappeClient,
        *,
        company: str,
        site: str = "",
        actor: ActorContext | None = None,
        authorizer: OperationAuthorizer | None = None,
        idempotency: IdempotencyStore | None = None,
    ) -> None:
        if not company or not company.strip():
            raise AgencyRequestRefused(
                "__init__",
                "the agency's legal Company is required: agency records must not be created "
                "without knowing which Company they belong to",
            )
        if getattr(transport, "WRITE_OPERATION", None) != AGENCY_WRITE_OPERATION:
            raise AgencyRequestRefused(
                "__init__",
                "the transport must be the agency Site transport, whose operations are the agency's "
                "own; a generic Frappe client would let this adapter act outside its boundary",
            )
        self.company = company.strip()
        self.site = (site or "").strip()
        if authorizer is not None:
            if not isinstance(authorizer, AgencyAuthorizer):
                raise AgencyRequestRefused(
                    "__init__", "an agency adapter requires an agency authorization boundary"
                )
            self._authorizer = authorizer
            self.site = self.site or authorizer.site
        elif actor is not None and self.site:
            self._authorizer = AgencyAuthorizer(
                AgencyContext(actor=actor, site=self.site, company=self.company)
            )
        else:
            # Fail closed: no boundary was supplied, so no operation is authorized.
            self._authorizer = DenyAllAuthorizer(
                "the agency adapter was constructed without an agency authorization boundary"
            )
        if not self.site:
            raise AgencyRequestRefused(
                "__init__", "the agency adapter requires the agency Site it is bound to"
            )
        if not isinstance(self._authorizer, DenyAllAuthorizer):
            if getattr(self._authorizer, "company", None) != self.company:
                raise AgencyRequestRefused(
                    "__init__",
                    "the authorization boundary and the adapter name different Companies",
                )
            if _normalise_url(getattr(self._authorizer, "transport_base_url", "")) != _normalise_url(
                self.site
            ):
                raise AgencyRequestRefused(
                    "__init__",
                    "the authorization boundary and the adapter name different Sites",
                )
        if _normalise_url(getattr(transport, "base_url", "")) != _normalise_url(self.site):
            raise AgencyRequestRefused(
                "__init__",
                f"the transport talks to {getattr(transport, 'base_url', '')!r} but the adapter is "
                f"bound to {self.site!r}",
            )
        self._transport = transport
        self._transport.ensure_authorizer(self._authorizer)
        self._idempotency = idempotency
        self._writer = (
            IdempotentWriter(store=idempotency) if idempotency is not None else None
        )

    # -- helpers ---------------------------------------------------------
    def _authorize(self, operation: str) -> None:
        self._authorizer.authorize(operation)

    def _writer_or_refuse(self, operation: str) -> IdempotentWriter:
        if self._writer is None:
            raise IdempotencyStoreUnavailable(
                f"{operation} requires a durable idempotency store; none was configured, so the "
                "write is refused rather than performed without a record"
            )
        return self._writer

    def _company(self, value: str, operation: str) -> str:
        """The agency's Company, or a refusal. Never a caller's choice."""
        if value is None or not str(value).strip():
            return self.company
        supplied = str(value).strip()
        if supplied != self.company:
            raise AgencyRequestRefused(
                operation,
                f"company {supplied!r} is not the agency's Company ({self.company!r}); agency "
                "records are only created in the agency's own Company",
            )
        return self.company

    def _supports_operation_key(self, doctype: str) -> bool:
        return bool(self._transport.supports_field(doctype, AGENCY_OPERATION_KEY_FIELD))

    def _find_by_operation_key(self, doctype: str, key: str) -> str | None:
        if not self._supports_operation_key(doctype):
            return None
        rows = self._transport.find_documents(
            doctype, [[AGENCY_OPERATION_KEY_FIELD, "=", key]], fields=["name"], limit=1
        )
        if not rows:
            return None
        name = rows[0].get("name")
        return str(name) if name else None

    def _create_once(
        self,
        *,
        operation: str,
        key: str,
        doctype: str,
        payload: Mapping[str, Any],
        find_existing,
        identity_keyed: bool = False,
    ) -> WriteResult:
        """Create one draft through the durable writer, or return the one already recorded."""
        writer = self._writer_or_refuse(operation)
        self._authorize(AGENCY_WRITE_OPERATION)
        supports_key = self._supports_operation_key(doctype)
        document = dict(payload)
        if supports_key:
            document[AGENCY_OPERATION_KEY_FIELD] = key
        result = writer.write(
            key=key,
            operation=f"agency_erpnext.{operation}",
            payload=dict(payload),
            fingerprint_payload={"identity": key} if identity_keyed else None,
            create=lambda: str(
                self._transport.create_document(doctype, document).get("name") or ""
            ),
            find_existing=find_existing,
            reconcile=lambda: self._find_by_operation_key(doctype, key),
        )
        if not result.remote_ref:
            raise AgencyRequestRefused(
                operation, f"the Site did not return a name for the created {doctype}"
            )
        return result

    # -- customer and project --------------------------------------------
    def ensure_customer(
        self,
        customer_name: str,
        *,
        customer_type: str = "Company",
        customer_group: str = "",
        territory: str = "",
    ) -> AgencyRecord:
        """Return the agency ERPNext Customer with this name, creating it once.

        `Customer` is autonamed by a naming series, so the name is the business identity the
        platform can match on; a replay finds the existing record instead of creating a second one.
        """
        name = _text(customer_name, "customer_name", "ensure_customer")
        if customer_type not in CUSTOMER_TYPES:
            raise AgencyRequestRefused(
                "ensure_customer",
                f"customer_type must be one of {', '.join(CUSTOMER_TYPES)}, not {customer_type!r}",
            )
        self._authorize(AGENCY_READ_OPERATION)
        payload = {
            "customer_name": name,
            "customer_type": customer_type,
            "customer_group": customer_group,
            "territory": territory,
        }
        result = self._create_once(
            operation="ensure_customer",
            key=f"agency:customer:{name}",
            doctype=CUSTOMER,
            payload=payload,
            identity_keyed=True,
            find_existing=lambda: self._first_name(
                CUSTOMER, [["customer_name", "=", name]]
            ),
        )
        return AgencyRecord(CUSTOMER, result.remote_ref, created=result.created)

    def ensure_project(
        self, project_name: str, *, naming_series: str, company: str = ""
    ) -> AgencyRecord:
        """Return the agency project with this name in the agency's Company, creating it once.

        `naming_series` is required by the DocType with no default, so it is the caller's to supply:
        the platform does not invent a naming series for someone else's books.

        The pre-read is scoped by Company as well as name. A project with the same name in another
        Company is a different project, and reusing it would attach agency work to someone else's
        books.
        """
        name = _text(project_name, "project_name", "ensure_project")
        series = _text(naming_series, "naming_series", "ensure_project")
        resolved = self._company(company, "ensure_project")
        self._authorize(AGENCY_READ_OPERATION)
        payload = {
            "project_name": name,
            "company": resolved,
            "naming_series": series,
        }
        result = self._create_once(
            operation="ensure_project",
            key=f"agency:project:{resolved}:{name}",
            doctype=PROJECT,
            payload=payload,
            identity_keyed=True,
            find_existing=lambda: self._first_name(
                PROJECT,
                [["project_name", "=", name], ["company", "=", resolved]],
                company=resolved,
            ),
        )
        return AgencyRecord(PROJECT, result.remote_ref, created=result.created)

    def ensure_task(
        self,
        *,
        subject: str,
        project: str = "",
        description: str = "",
        reference: str = "",
        priority: str = "",
    ) -> AgencyRecord:
        """Create the operational task once, and find it again on a replay.

        The human-facing work ("chase the supplier for a corrected invoice") is a native ERPNext
        `Task`, and the reference is what makes the create idempotent. A task is never submitted,
        because `Task` is not a submittable DocType.

        The reference is optional, and an absent one does not turn this into an unprotected create:
        the durable key is derived from the task's own identity either way.
        """
        title = _text(subject, "subject", "ensure_task")
        description_text = description
        if reference:
            description_text = f"{description}\n\nreference: {reference}".strip()
        self._authorize(AGENCY_READ_OPERATION)
        payload = {
            "subject": title,
            "project": project,
            "description": description_text,
            "priority": priority,
        }
        identity = reference or f"{title}:{project}"
        result = self._create_once(
            operation="ensure_task",
            key=f"agency:task:{identity}",
            doctype=TASK,
            payload=payload,
            identity_keyed=True,
            find_existing=lambda: self._first_name(
                TASK,
                [["subject", "=", title], ["description", "like", f"%{reference}%"]]
                if reference
                else [["subject", "=", title]],
            ),
        )
        return AgencyRecord(TASK, result.remote_ref, created=result.created)

    # -- commercial documents --------------------------------------------
    def create_quotation(
        self,
        *,
        customer: str,
        items: Sequence[Mapping[str, Any]],
        naming_series: str,
        currency: str,
        conversion_rate: str,
        selling_price_list: str,
        price_list_currency: str,
        plc_conversion_rate: str,
        idempotency_key: str,
        transaction_date: str = "",
        company: str = "",
    ) -> AgencyRecord:
        """Create a draft Quotation. Submitting it is a separate, approved decision."""
        resolved = self._company(company, "create_quotation")
        payload = {
            "naming_series": _text(naming_series, "naming_series", "create_quotation"),
            "quotation_to": "Customer",
            "party_name": _text(customer, "customer", "create_quotation"),
            "company": resolved,
            "currency": _text(currency, "currency", "create_quotation"),
            "conversion_rate": _text(conversion_rate, "conversion_rate", "create_quotation"),
            "selling_price_list": _text(
                selling_price_list, "selling_price_list", "create_quotation"
            ),
            "price_list_currency": _text(
                price_list_currency, "price_list_currency", "create_quotation"
            ),
            "plc_conversion_rate": _text(
                plc_conversion_rate, "plc_conversion_rate", "create_quotation"
            ),
            "items": _rows(items, "items", "create_quotation"),
        }
        if transaction_date:
            payload["transaction_date"] = transaction_date
        result = self._create_once(
            operation="create_quotation",
            key=_text(idempotency_key, "idempotency_key", "create_quotation"),
            doctype=QUOTATION,
            payload=payload,
            find_existing=None,
        )
        return AgencyRecord(QUOTATION, result.remote_ref, created=result.created)

    def create_timesheet(
        self,
        *,
        employee: str,
        time_logs: Sequence[Mapping[str, Any]],
        naming_series: str,
        idempotency_key: str,
        company: str = "",
    ) -> AgencyRecord:
        """Create a draft Timesheet from explicit time logs."""
        resolved = self._company(company, "create_timesheet")
        payload = {
            "naming_series": _text(naming_series, "naming_series", "create_timesheet"),
            "employee": _text(employee, "employee", "create_timesheet"),
            "company": resolved,
            "time_logs": _rows(time_logs, "time_logs", "create_timesheet"),
        }
        result = self._create_once(
            operation="create_timesheet",
            key=_text(idempotency_key, "idempotency_key", "create_timesheet"),
            doctype=TIMESHEET,
            payload=payload,
            find_existing=None,
        )
        return AgencyRecord(TIMESHEET, result.remote_ref, created=result.created)

    def create_sales_invoice(
        self,
        *,
        customer: str,
        items: Sequence[Mapping[str, Any]],
        naming_series: str,
        currency: str,
        conversion_rate: str,
        selling_price_list: str,
        price_list_currency: str,
        plc_conversion_rate: str,
        debit_to: str,
        idempotency_key: str,
        posting_date: str = "",
        project: str = "",
        company: str = "",
    ) -> AgencyRecord:
        """Create a draft agency Sales Invoice. It is not submitted here."""
        resolved = self._company(company, "create_sales_invoice")
        payload = {
            "naming_series": _text(naming_series, "naming_series", "create_sales_invoice"),
            "customer": _text(customer, "customer", "create_sales_invoice"),
            "company": resolved,
            "currency": _text(currency, "currency", "create_sales_invoice"),
            "conversion_rate": _text(conversion_rate, "conversion_rate", "create_sales_invoice"),
            "selling_price_list": _text(
                selling_price_list, "selling_price_list", "create_sales_invoice"
            ),
            "price_list_currency": _text(
                price_list_currency, "price_list_currency", "create_sales_invoice"
            ),
            "plc_conversion_rate": _text(
                plc_conversion_rate, "plc_conversion_rate", "create_sales_invoice"
            ),
            "debit_to": _text(debit_to, "debit_to", "create_sales_invoice"),
            "items": _rows(items, "items", "create_sales_invoice"),
        }
        if posting_date:
            payload["posting_date"] = posting_date
        if project:
            payload["project"] = project
        result = self._create_once(
            operation="create_sales_invoice",
            key=_text(idempotency_key, "idempotency_key", "create_sales_invoice"),
            doctype=SALES_INVOICE,
            payload=payload,
            find_existing=None,
        )
        return AgencyRecord(SALES_INVOICE, result.remote_ref, created=result.created)

    def create_payment_entry(
        self,
        *,
        payment_type: str,
        party_type: str,
        party: str,
        paid_from: str,
        paid_from_account_currency: str,
        paid_to: str,
        paid_to_account_currency: str,
        paid_amount: str,
        received_amount: str,
        source_exchange_rate: str,
        target_exchange_rate: str,
        naming_series: str,
        idempotency_key: str,
        references: Sequence[Mapping[str, Any]] = (),
        posting_date: str = "",
        company: str = "",
    ) -> AgencyRecord:
        """Create a draft Payment Entry, optionally allocated against invoices."""
        if payment_type not in PAYMENT_TYPES:
            raise AgencyRequestRefused(
                "create_payment_entry",
                f"payment_type must be one of {', '.join(PAYMENT_TYPES)}, not {payment_type!r}",
            )
        resolved = self._company(company, "create_payment_entry")
        payload: dict[str, Any] = {
            "naming_series": _text(naming_series, "naming_series", "create_payment_entry"),
            "payment_type": payment_type,
            "company": resolved,
            "party_type": _text(party_type, "party_type", "create_payment_entry"),
            "party": _text(party, "party", "create_payment_entry"),
            "paid_from": _text(paid_from, "paid_from", "create_payment_entry"),
            "paid_from_account_currency": _text(
                paid_from_account_currency, "paid_from_account_currency", "create_payment_entry"
            ),
            "paid_to": _text(paid_to, "paid_to", "create_payment_entry"),
            "paid_to_account_currency": _text(
                paid_to_account_currency, "paid_to_account_currency", "create_payment_entry"
            ),
            "paid_amount": _text(paid_amount, "paid_amount", "create_payment_entry"),
            "received_amount": _text(received_amount, "received_amount", "create_payment_entry"),
            "source_exchange_rate": _text(
                source_exchange_rate, "source_exchange_rate", "create_payment_entry"
            ),
            "target_exchange_rate": _text(
                target_exchange_rate, "target_exchange_rate", "create_payment_entry"
            ),
        }
        if posting_date:
            payload["posting_date"] = posting_date
        if references:
            payload["references"] = _rows(references, "references", "create_payment_entry")
        result = self._create_once(
            operation="create_payment_entry",
            key=_text(idempotency_key, "idempotency_key", "create_payment_entry"),
            doctype=PAYMENT_ENTRY,
            payload=payload,
            find_existing=None,
        )
        return AgencyRecord(PAYMENT_ENTRY, result.remote_ref, created=result.created)

    # -- readiness -------------------------------------------------------
    def missing_doctypes(self) -> tuple[str, ...]:
        """The agency DocTypes this credential cannot read on this Site."""
        return tuple(
            doctype
            for doctype in AGENCY_REQUIRED_DOCTYPES
            if not self._transport.doctype_available(doctype)
        )

    # -- internals -------------------------------------------------------
    def _first_name(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        company: str = "",
    ) -> str | None:
        """The existing record's name, or None.

        When a Company is given, a row that came back without that Company is not accepted: the
        pre-read must prove the record belongs to the agency's Company, not merely match a name.
        """
        rows = self._transport.find_documents(doctype, filters, fields=["name", "company"] if company else ["name"], limit=1)
        if not rows:
            return None
        row = rows[0]
        if company and str(row.get("company") or "") != company:
            raise AgencyRequestRefused(
                f"find {doctype}",
                f"the {doctype} the Site returned is not in the agency's Company {company!r}",
            )
        name = row.get("name")
        return str(name) if name else None


__all__ = [
    "AGENCY_OPERATION_KEY_FIELD",
    "AGENCY_READ_OPERATION",
    "AGENCY_REQUIRED_DOCTYPES",
    "AGENCY_WRITE_OPERATION",
    "AgencyErpNext",
    "AgencyRecord",
    "AgencyRequestRefused",
    "AgencySiteTransport",
    "CUSTOMER",
    "PAYMENT_ENTRY",
    "PROJECT",
    "QUOTATION",
    "SALES_INVOICE",
    "TASK",
    "TIMESHEET",
]
