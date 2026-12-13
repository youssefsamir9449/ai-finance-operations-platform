"""The agency's own ERPNext operations: quotations, projects, tasks, timesheets, invoices, payments.

This is the agency as a business, not a customer's books. It talks to the **agency's** Frappe Site
through the same shared client as CRM, because they are the same Site, and it holds the agency's
legal Company so a caller cannot silently post into the wrong one.

Three boundaries are enforced here rather than documented and hoped for:

* **Company.** The Company on this adapter is the authoritative one. A caller may leave it out; a
  caller may not supply a different one, and the refusal happens before any request is built. The
  project pre-read is scoped by Company as well as name, so a project that belongs to another Company
  can never be mistaken for the agency's.
* **Company on update.** A Company-scoped document is not written through the REST resource routes at
  all. A pre-read followed by a PUT leaves the document's Company unestablished at the moment of the
  write, and Frappe's REST surface offers no conditional update to close that, so the PUT is refused
  and the update goes through one Site-side method (`conditional_company_update`) that locks the
  document, checks its Company, refuses a reassignment and applies an allowlisted change. A Site that
  does not have that method refuses the update: the constraint is reported, not papered over.
* **Completeness.** A list page is not evidence of a complete set. Every completeness-required
  pre-read and operation-key reconciliation uses one named Site-side POST operation, which calls
  permission-aware `frappe.get_list()` once with a fixed 501-row limit and refuses overflow. There is
  no client-side count/page fallback. Ordinary pagination remains a separate method (`list_page`)
  that claims nothing about the rest of the set.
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
from typing import Any, Callable, Mapping, Sequence, cast

import httpx

from finance_platform.domain.idempotency import (
    IdempotentWriter,
    IdempotencyStore,
    IdempotencyStoreUnavailable,
    OperationState,
    WriteResult,
)
from finance_platform.integrations.base import (
    ForbiddenError,
    MalformedResponse,
    NotFoundError,
    PermanentError,
    TransientError,
    json_body,
)
from finance_platform.integrations.erpnext.completeness import (
    ResultIncomplete,
    read_complete,
)
from finance_platform.integrations.frappe.client import (
    DoctypeProbe,
    FrappeClient,
    ResourceRoute,
    json_parameter,
    normalise_url,
    resource_route,
)
from finance_platform.security.authorization import (
    AgencyAuthorizer,
    AgencyContext,
    AuthorizationBoundary,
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

#: ERPNext's own CRM Settings, a Single DocType in ERPNext itself. Do not confuse it with the CRM
#: app's `ERPNext CRM Settings`: this one gates `erpnext.crm.frappe_crm_api.create_customer`, which
#: is the single function every native CRM Customer-creation path funnels into at the pinned
#: revision (`erpnext@316a03a`, `crm@b625726a`). Its `enable_frappe_crm_data_synchronization`
#: check runs as the first statement of that function, *before* the `is_crm_installed()` shortcut,
#: so it holds even on the same-site CRM+ERPNext installation the Agency Site uses. While it stays
#: clear (its pinned default), no native path can create a Customer; `get_local_customer` still
#: resolves a Deal the platform has already linked, so native processing reuses the platform's
#: Customer instead of creating one.
ERPNEXT_CRM_SYNC_SETTINGS = "CRM Settings"
ERPNEXT_CRM_SYNC_FIELD = "enable_frappe_crm_data_synchronization"

#: The DocTypes the agency operations need. A Site missing one is not ready for them.
#: `CRM Settings` is needed to read the native Customer-creation gate; it is read-only through
#: this transport (see `AGENCY_READ_ONLY_DOCTYPES`).
AGENCY_REQUIRED_DOCTYPES: tuple[str, ...] = (
    CUSTOMER,
    QUOTATION,
    PROJECT,
    TASK,
    TIMESHEET,
    SALES_INVOICE,
    PAYMENT_ENTRY,
    ERPNEXT_CRM_SYNC_SETTINGS,
)

#: The custom field the platform uses to make an uncertain create reconcilable on the remote side.
#: It is not part of stock ERPNext: docs/integrations/erpnext.md states the prerequisite, and
#: `supports_field` is the check. Without it an ambiguous create is recorded as uncertain and is not
#: retried, because nothing could tell a retry from a duplicate.
AGENCY_OPERATION_KEY_FIELD = "platform_operation_key"

#: The custom field that makes an agency Customer identifiable by the CRM Organization it belongs to.
#: It holds the CRM Organization's *document name*, never its display name: two Organizations may share
#: a display name, and a name is not an identity. The field must be unique on the Site - the unique
#: index is the final control against two Customers for one Organization - and
#: `customer_organization_identity_supported` is the check that it exists. See
#: docs/integrations/erpnext.md for the exact definition and the readiness validation.
CUSTOMER_ORGANIZATION_FIELD = "platform_crm_organization"

#: The custom field that makes an agency Customer identifiable by the CRM Contact it belongs to, for
#: a person who is a legal customer on their own (`customer_type` "Individual"). It holds the
#: framework `Contact` document's *name*, never a person's display name or email: those are values
#: two people can share, and a legal identity must be a record. Like the Organization field it is
#: unique on the Site, so one Contact resolves to at most one Individual Customer however many Deals
#: carry it. See docs/integrations/erpnext.md for the definition and the readiness validation.
CUSTOMER_CONTACT_FIELD = "platform_crm_contact"

#: The custom field Frappe CRM adds to Customer to record the Deal a customer came from. It is the
#: reverse of the Deal's own `erpnext_customer` field, and it is read-only upstream: the CRM sets it
#: when the CRM creates a Customer. The platform sets it only when it created the Customer itself and
#: the field is empty, which is why the write is a single allowlisted field and nothing else.
CUSTOMER_DEAL_FIELD = "crm_deal"

PAYMENT_TYPES = ("Receive", "Pay", "Internal Transfer")

AGENCY_READ_OPERATION = "agency_erpnext.read_document"
AGENCY_WRITE_OPERATION = "agency_erpnext.create_draft"

#: The one RPC route this transport may send. A Frappe Site cannot prove a document's Company at the
#: moment it writes it through the REST resource routes, so a Company-scoped update goes through a
#: Site-side method that locks the document, checks its Company and applies an allowlisted change in
#: one server-side operation. The path is written out in full here and matched exactly: it is a named
#: exception to "no RPC", not a general escape hatch.
CONDITIONAL_UPDATE_METHOD = "finance_platform_staging.company_update.conditional_update"
CONDITIONAL_UPDATE_PATH = f"/api/method/{CONDITIONAL_UPDATE_METHOD}"

#: The only complete-read operation. It is a named POST endpoint, not a general RPC facility.
AGENCY_COMPLETE_READ_METHOD = "finance_platform_staging.agency_reads.complete_read"
AGENCY_COMPLETE_READ_PATH = f"/api/method/{AGENCY_COMPLETE_READ_METHOD}"

#: The origin claim: the one RPC that establishes a Customer's originating Deal. A pre-read
#: followed by a PUT is not atomic - two provisioning requests for one legal identity can both read
#: an empty `crm_deal` and each overwrite the other's origin - so the assignment happens in one
#: Site-side transaction that locks the row, writes the field only when it is empty, and answers
#: with the persisted value. Like the conditional update it is a named exception to "no RPC",
#: written out in full and matched exactly, not a general escape hatch.
CUSTOMER_ORIGIN_CLAIM_METHOD = "finance_platform_staging.customer_origin.claim_origin"
CUSTOMER_ORIGIN_CLAIM_PATH = f"/api/method/{CUSTOMER_ORIGIN_CLAIM_METHOD}"

#: The fields the Site-side conditional update may change on a Company-scoped document. Anything else
#: is refused on this side and again on the Site, because a field list that lives in one place only is
#: a field list that widens by accident.
CONDITIONAL_UPDATE_FIELDS: frozenset[str] = frozenset(
    {
        "status",
        "project_name",
        "expected_start_date",
        "expected_end_date",
        "description",
        "remarks",
        "title",
        "subject",
        "hours",
        "notes",
    }
)

#: The largest set of rows a completeness-required agency read will verify. Beyond it the read is
#: refused: a decision that needs the whole set cannot be made on part of one.
AGENCY_LIST_MAX_ROWS = 500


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

#: DocTypes this transport may read but never write. The ERPNext-side native Customer-creation gate
#: lives in `CRM Settings`, and a gate the platform cannot read is a gate it cannot verify - so the
#: DocType is readable. It is not writable through this transport: the agency adapter has no typed
#: operation that writes it, and the boundary here keeps even an inherited generic write out, so a
#: caller who reaches the private client still cannot flip a Site-wide switch with it.
AGENCY_READ_ONLY_DOCTYPES: frozenset[str] = frozenset({ERPNEXT_CRM_SYNC_SETTINGS})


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
    READ_ONLY_DOCTYPES = AGENCY_READ_ONLY_DOCTYPES

    #: The query parameters each route may carry. Anything else - `or_filters`, a second filter
    #: dialect, a field list on a single read - is refused rather than forwarded to the Site.
    ALLOWED_PARAMS = AGENCY_ROUTE_PARAMS

    @property
    def company(self) -> str:
        """The Company this client may act for, from the authority it was composed with."""
        return str(getattr(self._authorizer, "company", "") or "")

    def ensure_authorizer(
        self, authorizer: OperationAuthorizer, *, allow_same_authority: bool = True
    ) -> None:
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

    def _conditional_update_request(
        self, method: str, path: str, *, json: Any | None, **kw: Any
    ) -> dict[str, Any]:
        """The one RPC this transport sends: a Site-side, Company-checked conditional update.

        Everything about the call is decided here, before it is built: the route is this exact path
        and a POST, the DocType must be one the agency scopes by Company, the document must be named,
        the change must be a non-empty mapping of allowlisted fields that does not name `company` or
        `name`, and the Company sent is the transport's own - never a caller's.

        The answer is not taken on trust either. The Site reports the Company it validated and whether
        it applied the change; an answer that names another Company, omits the Company, or does not
        say the change was applied is a refusal. A Site without the endpoint refuses the request
        (404), which is reported as the operational constraint it is rather than retried as a
        transport error.
        """
        if str(method).upper() != "POST":
            raise AgencyRequestRefused("conditional update", "the Site-side update is a POST")
        if not isinstance(json, Mapping):
            raise AgencyRequestRefused(
                "conditional update", "the Site-side update takes one object of parameters"
            )
        json = cast("Mapping[str, Any]", json)
        unknown = set(json) - {"doctype", "name", "values", "company"}
        if unknown:
            raise AgencyRequestRefused(
                "conditional update", f"the Site-side update does not take {sorted(unknown)}"
            )
        doctype = str(json.get("doctype") or "")
        name = str(json.get("name") or "")
        values = json.get("values")
        if doctype not in AGENCY_COMPANY_SCOPED_DOCTYPES:
            raise AgencyRequestRefused(
                "conditional update",
                f"{doctype!r} is not a Company-scoped agency DocType, so there is nothing for this "
                "operation to establish",
            )
        if not name:
            raise AgencyRequestRefused(
                "conditional update", "an update must name the document it updates"
            )
        if not isinstance(values, Mapping) or not values:
            raise AgencyRequestRefused(
                "conditional update", "an update must carry the fields it changes"
            )
        values = cast("Mapping[str, Any]", values)
        forbidden = set(values) & {"company", "name", "doctype", "modified", "owner"}
        if forbidden:
            raise AgencyRequestRefused(
                "conditional update",
                f"the Site-side update does not change {sorted(forbidden)}: a Company-scoped update "
                "cannot reassign a document",
            )
        unsupported = set(values) - CONDITIONAL_UPDATE_FIELDS
        if unsupported:
            raise AgencyRequestRefused(
                "conditional update", f"the Site-side update does not change {sorted(unsupported)}"
            )
        company = self.company
        if not company:
            raise AgencyRequestRefused(
                "conditional update", "this transport has no agency Company bound to it"
            )
        supplied = str(json.get("company") or "")
        if supplied and supplied != company:
            raise AgencyRequestRefused(
                "conditional update",
                f"a conditional update for Company {supplied!r} is not one this transport may send; "
                f"it acts for {company!r}",
            )
        self._authorize(self.WRITE_OPERATION)
        payload = {"doctype": doctype, "name": name, "values": dict(values), "company": company}
        try:
            response = super().request("POST", path, json=payload, **kw)
        except ForbiddenError as exc:
            # The Site refused it: the document is not in this Company, or the credential may not
            # write it. Both are answers about the update, not transport failures, so the caller sees
            # the platform's own refusal carrying the Site's reason.
            raise AgencyRequestRefused(
                "conditional update", f"the Site refused the update: {exc}"
            ) from exc
        except NotFoundError as exc:
            raise AgencyRequestRefused(
                "conditional update",
                "the Site has no conditional-update endpoint "
                f"({CONDITIONAL_UPDATE_METHOD}), so an update that checks the document's Company at "
                "the moment it writes cannot be made here. The document was not changed: deploy the "
                "staging extension before writing Company-scoped documents",
            ) from exc
        body = json_body(response, service=self.service, operation="conditional update")
        message = cast("Mapping[str, Any]", body).get("message") if isinstance(body, Mapping) else None
        if not isinstance(message, Mapping):
            raise AgencyRequestRefused(
                "conditional update",
                "the Site's answer does not carry a result object, so nothing can be confirmed",
            )
        message = cast("Mapping[str, Any]", message)
        answered = str(message.get("company") or "")
        if answered != company:
            raise AgencyRequestRefused(
                "conditional update",
                f"the Site answered for Company {answered or 'none'!r}, not {company!r}; the update "
                "is not the one this transport asked for",
            )
        if message.get("updated") is not True:
            raise AgencyRequestRefused(
                "conditional update",
                f"the Site did not confirm the update: {message.get('reason') or message!r}",
            )
        return dict(message)
    def _complete_read_request(
        self, method: str, path: str, *, json: Any | None, **kw: Any
    ) -> list[dict[str, Any]]:
        """Read one complete set through the exact permission-aware Site-side endpoint."""
        if str(method).upper() != "POST":
            raise AgencyRequestRefused("complete agency read", "the Site-side complete read is POST-only")
        if not isinstance(json, Mapping):
            raise AgencyRequestRefused("complete agency read", "the Site-side read takes one object")
        json = cast("Mapping[str, Any]", json)
        allowed = {"doctype", "filters", "fields", "company"}
        unknown = set(json) - allowed
        if unknown or set(json) != allowed:
            raise AgencyRequestRefused(
                "complete agency read",
                f"the Site-side read has missing or unsupported arguments: {sorted(unknown)}",
            )

        doctype = json.get("doctype")
        if not isinstance(doctype, str) or doctype not in self.ALLOWED_DOCTYPES:
            raise AgencyRequestRefused("complete agency read", f"{doctype!r} is not an agency DocType")
        filters = _load_json_param(json.get("filters"), "filters", "complete agency read")
        fields = _load_json_param(json.get("fields"), "fields", "complete agency read")
        if not isinstance(filters, list) or not isinstance(fields, list) or not fields:
            raise AgencyRequestRefused(
                "complete agency read", "filters and fields must be JSON lists, and fields cannot be empty"
            )
        if not all(isinstance(field, str) and field.strip() for field in fields):
            raise AgencyRequestRefused("complete agency read", "fields must contain non-empty field names")
        if len(fields) > 40 or len(set(fields)) != len(fields):
            raise AgencyRequestRefused("complete agency read", "fields are duplicated or exceed the limit")
        if "name" not in fields:
            raise AgencyRequestRefused("complete agency read", "the name identity field is required")

        if doctype in self.COMPANY_SCOPED_DOCTYPES:
            filters = self._scoped_filters(filters, "complete agency read")
            if "company" not in fields:
                fields.append("company")
            supplied_company = json.get("company")
            if supplied_company not in (None, "", self.company):
                raise AgencyRequestRefused(
                    "complete agency read",
                    "the requested Company is not the transport's independently bound Company",
                )
            company = self.company
        else:
            if json.get("company") not in (None, ""):
                raise AgencyRequestRefused(
                    "complete agency read", "a non-Company-scoped read cannot carry Company authority"
                )
            company = None

        self._authorize(self.READ_OPERATION)
        payload = {
            "doctype": doctype,
            "filters": filters,
            "fields": fields,
            "company": company,
        }
        try:
            response = super().request("POST", path, json=payload, **kw)
        except NotFoundError as exc:
            raise AgencyRequestRefused(
                "complete agency read",
                "the Site does not have the required single-query complete-read endpoint "
                f"({AGENCY_COMPLETE_READ_METHOD}); no multi-request fallback was attempted",
            ) from exc

        body = json_body(response, service=self.service, operation="complete agency read")
        message = cast("Mapping[str, Any]", body).get("message") if isinstance(body, Mapping) else None
        if not isinstance(message, Mapping) or cast("Mapping[str, Any]", message).get("doctype") != doctype:
            raise MalformedResponse(
                self.service, "complete agency read", "the Site did not return the expected result object"
            )
        message = cast("Mapping[str, Any]", message)
        if message.get("company") != company:
            raise MalformedResponse(
                self.service, "complete agency read", "the Site answered for a different Company"
            )
        if message.get("read_consistency") != "single-permission-aware-query":
            raise MalformedResponse(
                self.service,
                "complete agency read",
                "the Site did not attest to one permission-aware list evaluation",
            )
        rows = message.get("rows")
        if not isinstance(rows, list):
            raise MalformedResponse(
                self.service, "complete agency read", "the Site result does not contain a row list"
            )
        row_objects = cast("list[object]", rows)
        if len(row_objects) > AGENCY_LIST_MAX_ROWS:
            raise MalformedResponse(
                self.service, "complete agency read", "the Site exceeded the 500-row maximum"
            )
        for index, row in enumerate(row_objects):
            if not isinstance(row, Mapping):
                raise MalformedResponse(
                    self.service, "complete agency read", f"row {index} is not an object"
                )
            row_object = cast("Mapping[str, Any]", row)
            if doctype in self.COMPANY_SCOPED_DOCTYPES:
                self._check_record_company(doctype, row_object, "complete agency read")
        return [dict(cast("Mapping[str, Any]", row)) for row in row_objects]

    def complete_documents(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str],
        operation: str,
    ) -> list[dict[str, Any]]:
        """One named Site-side request returns the complete bounded set or refuses it."""
        return self._complete_read_request(
            "POST",
            AGENCY_COMPLETE_READ_PATH,
            json={
                "doctype": doctype,
                "filters": list(filters),
                "fields": list(fields),
                "company": self.company if doctype in self.COMPANY_SCOPED_DOCTYPES else None,
            },
        )

    def _customer_origin_claim_request(
        self, method: str, path: str, *, json: Any | None, **kw: Any
    ) -> dict[str, Any]:
        """The origin claim: one Site-side conditional assignment of a Customer's originating Deal.

        Everything about the call is decided here, before it is built: the route is this exact path
        and a POST, the request is exactly a customer name and a Deal name, and the write authority
        is this transport's own. The endpoint changes no other field, no other DocType and nothing
        at all when the Customer already records an origin.

        The answer is the Site's report of the persisted record and is not taken on trust: it must
        name the Customer that was asked for, carry a non-empty origin, and say whether this
        request's Deal was the one written. A Site without the endpoint refuses the request (404
        without a `DoesNotExistError` document refusal), which is reported as the operational
        constraint it is - the origin is never assigned through a fallback read-then-PUT.
        """
        if str(method).upper() != "POST":
            raise AgencyRequestRefused("origin claim", "the Site-side origin claim is a POST")
        if not isinstance(json, Mapping):
            raise AgencyRequestRefused(
                "origin claim",
                "the Site-side origin claim takes exactly a customer name and a deal name",
            )
        claim_json = cast("Mapping[str, Any]", json)
        if set(claim_json) != {"customer", "deal"}:
            raise AgencyRequestRefused(
                "origin claim",
                "the Site-side origin claim takes exactly a customer name and a deal name",
            )
        customer = str(claim_json.get("customer") or "")
        deal = str(claim_json.get("deal") or "")
        if not customer or not deal:
            raise AgencyRequestRefused(
                "origin claim", "the origin claim names the Customer and the Deal it came from"
            )
        self._authorize(self.WRITE_OPERATION)
        payload = {"customer": customer, "deal": deal}
        try:
            response = super().request("POST", path, json=payload, **kw)
        except NotFoundError as exc:
            if getattr(exc, "code", None) == "DoesNotExistError":
                # The Customer named in the claim does not exist; that is a missing record, not a
                # missing endpoint, and it propagates as the not-found it is.
                raise
            raise AgencyRequestRefused(
                "origin claim",
                "the Site has no customer-origin endpoint "
                f"({CUSTOMER_ORIGIN_CLAIM_METHOD}), so a Customer's originating Deal cannot be "
                "established atomically here: a read followed by a PUT would let two requests "
                "overwrite each other's origin. The Customer was not changed: deploy the staging "
                "extension before provisioning a customer",
            ) from exc
        except ForbiddenError as exc:
            raise AgencyRequestRefused(
                "origin claim", f"the Site refused the origin claim: {exc}"
            ) from exc
        body = json_body(response, service=self.service, operation="origin claim")
        message = cast("Mapping[str, Any]", body).get("message") if isinstance(body, Mapping) else None
        if not isinstance(message, Mapping):
            raise AgencyRequestRefused(
                "origin claim",
                "the Site's answer does not carry a result object, so nothing can be confirmed",
            )
        message = cast("Mapping[str, Any]", message)
        answered = str(message.get("customer") or "")
        if answered != customer:
            raise AgencyRequestRefused(
                "origin claim",
                f"the Site answered for Customer {answered or 'none'!r}, not {customer!r}; the "
                "claim is not the one this transport sent",
            )
        origin = message.get("crm_deal")
        if not isinstance(origin, str) or not origin:
            raise AgencyRequestRefused(
                "origin claim",
                f"the Site reported no persisted originating Deal on customer {customer}, so "
                "nothing was established",
            )
        claimed = message.get("claimed")
        if not isinstance(claimed, bool):
            raise AgencyRequestRefused(
                "origin claim",
                f"the Site did not report whether the claim wrote customer {customer}'s origin",
            )
        if claimed and origin != deal:
            raise AgencyRequestRefused(
                "origin claim",
                f"the Site claims to have written deal {origin!r} while this request asked for "
                f"{deal!r}; the answer is not the claim that was sent",
            )
        return {"customer": customer, "crm_deal": origin, "claimed": claimed}

    def claim_customer_origin(self, customer: str, deal: str) -> dict[str, Any]:
        """Ask the Site to establish the originating Deal on one Customer, once."""
        return self._customer_origin_claim_request(
            "POST", CUSTOMER_ORIGIN_CLAIM_PATH, json={"customer": customer, "deal": deal}
        )

    def _scoped_filters(self, filters: Sequence[Any] | None, operation: str) -> list[Any]:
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
            parts = cast("Sequence[Any]", condition) if isinstance(condition, (list, tuple)) else None
            if parts is None or len(parts) < 3:
                raise AgencyRequestRefused(operation, f"{condition!r} is not a filter condition")
            fieldname, operator, value = parts[0], parts[1], parts[2]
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

    def _check_written_company(
        self, doctype: str, document: Mapping[str, Any] | None, operation: str
    ) -> None:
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

    def _check_record_company(
        self, doctype: str, document: Mapping[str, Any] | None, operation: str
    ) -> None:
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

    def _check_answer(
        self, route: str, doctype: str, response: httpx.Response, operation: str
    ) -> None:
        """A filter is what was asked for; the answer is what was received. Check the answer."""
        if doctype not in self.COMPANY_SCOPED_DOCTYPES:
            return
        try:
            body = response.json()
        except ValueError:
            # Not JSON: the typed method's envelope validation refuses it, so there is no row to
            # attribute here and nothing is returned to a caller.
            return
        envelope = cast("Mapping[str, Any]", body) if isinstance(body, Mapping) else None
        data = envelope.get("data") if envelope is not None else None
        if route in {"get", "create", "update"}:
            # A written document whose answer names another Company is not the document this
            # transport is allowed to have written, so it is refused rather than reported as a
            # successful, verified update.
            self._check_record_company(doctype, data, operation)
            return
        if route == "list" and isinstance(data, list):
            for row in cast("list[object]", data):
                self._check_record_company(
                    doctype, cast("Mapping[str, Any]", row) if isinstance(row, Mapping) else None, operation
                )

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any | None = None,
        **kw: Any,
    ) -> Any:
        """Send one request for the agency Site, or refuse it.

        The two Site-side RPC paths answer with the document they validated rather than with the
        transport's response, so this returns the framework response for resource routes and the
        parsed result for those two.

        This is the choke point, and it is the whole boundary: the route, the DocType, the Company
        filter, the fields needed to attribute the answer, the Company on a written document and the
        Company on every returned record are all decided here, before and after the single call to
        the framework's client. There is no flag to set and no window to open, so reaching this
        method directly grants nothing that the typed methods do not.
        """
        if str(path) == CONDITIONAL_UPDATE_PATH:
            return self._conditional_update_request(method, path, json=json, **kw)
        if str(path) == AGENCY_COMPLETE_READ_PATH:
            return self._complete_read_request(method, path, json=json, **kw)
        if str(path) == CUSTOMER_ORIGIN_CLAIM_PATH:
            return self._customer_origin_claim_request(method, path, json=json, **kw)
        route = self._route(method, path)
        doctype = route.doctype
        operation = f"{route.operation} {doctype}"
        # Authorization first, at the boundary. The typed methods authorize too; this is the same
        # authority checked again where the request is actually built, so a caller who reaches this
        # method directly cannot send anything the typed methods would not.
        self.authorize_route(route)
        self._check_doctype(doctype, operation)
        if doctype in self.READ_ONLY_DOCTYPES and route.operation in {"create", "update"}:
            raise AgencyRequestRefused(
                operation,
                f"{doctype} is read-only through the agency transport: the platform reads its "
                "settings and never writes them, so a Site-wide switch cannot be flipped here",
            )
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
                scoped_params["filters"] = json_parameter(self._scoped_filters(filters, operation))
                if route.operation == "list":
                    fields = _load_json_param(scoped_params.get("fields"), "fields", operation)
                    if fields is not None and "company" not in fields:
                        scoped_params["fields"] = json_parameter([*fields, "company"])
            elif route.operation == "create":
                self._check_written_company(doctype, json, operation)
            elif route.operation == "update":
                # A Company-scoped document is never written through the resource routes. A payload
                # that names another Company is refused outright, and a payload that leaves `company`
                # out proves nothing: a pre-read followed by a PUT leaves the document's Company
                # unestablished at the moment of the write, and Frappe's REST surface offers no
                # conditional update to close that. So the path is closed rather than documented as a
                # residual: Company-scoped updates go through `conditional_company_update`, which the
                # Site applies in one locked operation.
                raise AgencyRequestRefused(
                    operation,
                    "a Company-scoped document is updated through the Site-side conditional update, "
                    "not through a PUT: a PUT cannot prove the document's Company at the moment it "
                    "is written",
                )
        response = super().request(
            method, path, params=scoped_params or None, json=json, **kw
        )
        if scoped and route.operation in {"get", "list", "create", "update"}:
            self._check_answer(route.operation, doctype, response, operation)
        return response

    # -- the Site-side conditional update ---------------------------------
    def conditional_company_update(
        self, doctype: str, name: str, values: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Change allowlisted fields of a Company-scoped document in one Site-side operation.

        The Company is the transport's own, and the Site answers with the Company it validated. What
        this proves is what the Site reports: that the document was in the agency's Company when the
        lock was taken, that the change was applied, and that the document is still in that Company
        afterwards. What it does not prove is anything about the Site's own correctness - that is Gate
        A18, which needs a real Site.
        """
        return self._conditional_update_request(
            "POST",
            CONDITIONAL_UPDATE_PATH,
            json={"doctype": doctype, "name": name, "values": dict(values), "company": self.company},
        )

    # -- reads ------------------------------------------------------------
    def find_documents(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str] | None = None,
        **kw: Any,
    ) -> list[Mapping[str, Any]]:
        """A list read. The Company filter is added by `request()`; the field is not the caller's."""
        rows = super().find_documents(doctype, filters, fields=fields, **kw)
        if doctype in self.COMPANY_SCOPED_DOCTYPES and fields is not None and "company" not in fields:
            # `request()` added `company` so each row could be attributed; a caller that did not ask
            # for it does not receive it.
            stripped: list[Mapping[str, Any]] = [
                {key: value for key, value in row.items() if key != "company"} for row in rows
            ]
            return stripped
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
    READ_ONLY_DOCTYPES = AGENCY_READ_ONLY_DOCTYPES

    def __init__(self, *args: Any, **kw: Any) -> None:
        self.__site = _AgencySiteClient(*args, **kw)

    # -- what a holder may see -------------------------------------------
    @property
    def base_url(self) -> str:
        return self.__site.base_url

    @property
    def authorizer(self) -> OperationAuthorizer:
        return self.__site.authorizer

    @property
    def boundary(self) -> AuthorizationBoundary:
        return self.__site.boundary

    @property
    def company(self) -> str:
        return self.__site.company

    def ensure_authorizer(
        self, authorizer: OperationAuthorizer, *, allow_same_authority: bool = True
    ) -> None:
        self.__site.ensure_authorizer(authorizer, allow_same_authority=allow_same_authority)

    def bind_authorizer(self, authorizer: OperationAuthorizer) -> None:
        self.__site.bind_authorizer(authorizer)

    def close(self) -> None:
        self.__site.close()

    # -- the operations it exists for ------------------------------------
    def get_document(self, doctype: str, name: str) -> dict[str, Any]:
        return self.__site.get_document(doctype, name)

    def find_documents(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str] | None = None,
        **kw: Any,
    ) -> list[Mapping[str, Any]]:
        return self.__site.find_documents(doctype, filters, fields=fields, **kw)

    def count_documents(self, doctype: str, filters: Sequence[Sequence[Any]]) -> int:
        return self.__site.count_documents(doctype, filters)

    def create_document(self, doctype: str, document: Mapping[str, Any]) -> dict[str, Any]:
        return self.__site.create_document(doctype, document)

    def conditional_company_update(
        self, doctype: str, name: str, values: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self.__site.conditional_company_update(doctype, name, values)

    def claim_customer_origin(self, customer: str, deal: str) -> dict[str, Any]:
        return self.__site.claim_customer_origin(customer, deal)

    def complete_documents(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str],
        operation: str,
    ) -> list[dict[str, Any]]:
        return self.__site.complete_documents(
            doctype,
            filters,
            fields=fields,
            operation=operation,
        )

    def update_document(
        self, doctype: str, name: str, document: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self.__site.update_document(doctype, name, document)

    def doctype_available(self, doctype: str) -> bool:
        return self.__site.doctype_available(doctype)

    def probe_doctype(self, doctype: str) -> DoctypeProbe:
        return self.__site.probe_doctype(doctype)

    def supports_field(self, doctype: str, fieldname: str) -> bool:
        return self.__site.supports_field(doctype, fieldname)


def _load_json_param(raw: Any, label: str, operation: str) -> list[Any] | None:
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
    return list(cast("Sequence[Any]", value))


@dataclass(frozen=True)
class AgencyRecord:
    """A record this module created or found, identified the way ERPNext identifies it."""

    doctype: str
    name: str
    created: bool


@dataclass(frozen=True)
class CustomerIdentityView:
    """What a Customer's own record says about its legal identity.

    The four facts every adoption is verified against: the Customer type the DocType declares, the
    CRM Organization or CRM Contact it is identified by, and the Deal it records as its origin.
    Empty strings are the record's own answer, never a substitute for a read that failed.
    """

    name: str
    customer_type: str
    crm_organization: str = ""
    crm_contact: str = ""
    crm_deal: str = ""


@dataclass(frozen=True)
class CustomerOriginClaim:
    """What one atomic origin claim established, read from the Site's persisted record.

    `origin` is the Deal the Customer's locked row held when the Site's transaction ended - this
    request's Deal when `claimed` is True, or the Deal a concurrent request committed first.
    `claimed` is False for a concurrent winner and for a repeat of an origin already established,
    because in both cases this request wrote nothing.
    """

    customer: str
    origin: str
    claimed: bool


def _text(value: object, label: str, operation: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AgencyRequestRefused(operation, f"{label} is required and must be non-empty text")
    return value.strip()


def _rows(rows: Sequence[object] | None, label: str, operation: str) -> list[dict[str, Any]]:
    if not rows:
        raise AgencyRequestRefused(operation, f"{label} must contain at least one row")
    out: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise AgencyRequestRefused(operation, f"{label}[{index}] is not an object")
        out.append(dict(cast("Mapping[str, Any]", row)))
    return out


class AgencyErpNext:
    """Typed agency operations over one transport bound to the agency's Site and Company."""

    def __init__(
        self,
        transport: AgencySiteTransport,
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
            if normalise_url(getattr(self._authorizer, "transport_base_url", "")) != normalise_url(
                self.site
            ):
                raise AgencyRequestRefused(
                    "__init__",
                    "the authorization boundary and the adapter name different Sites",
                )
        if normalise_url(getattr(transport, "base_url", "")) != normalise_url(self.site):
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

    def _company(self, value: str | None, operation: str) -> str:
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
        """The document a previous attempt created under this key, or None.

        A `limit=1` read cannot tell one match from five, and this answer decides whether a create is
        adopted or repeated, so it is a completeness-required read: every matching row is read, and
        more than one is a refusal rather than a silent choice between them.
        """
        if not self._supports_operation_key(doctype):
            return None
        rows = read_complete(
            self._transport,
            doctype=doctype,
            filters=[[AGENCY_OPERATION_KEY_FIELD, "=", key]],
            fields=["name"],
            operation=f"find {doctype} by operation key",
        )
        if not rows:
            return None
        if len(rows) > 1:
            raise AgencyRequestRefused(
                f"find {doctype} by operation key",
                f"{len(rows)} {doctype} records carry the operation key {key!r}; the platform cannot "
                "tell which one a previous attempt created, so none is adopted",
            )
        name = rows[0].get("name")
        return str(name) if name else None

    def _create_once(
        self,
        *,
        operation: str,
        key: str,
        doctype: str,
        payload: Mapping[str, Any],
        find_existing: Callable[[], str | None] | None,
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
        crm_organization: str = "",
        crm_contact: str = "",
        customer_group: str = "",
        territory: str = "",
    ) -> AgencyRecord:
        """Return the Customer for this one legal CRM identity, creating it once.

        The identity is a CRM record, never a display name: either the CRM Organization's document
        name (`platform_crm_organization`, `customer_type` \"Company\") or the CRM Contact
        document's name (`platform_crm_contact`, `customer_type` \"Individual\"). Exactly one of the
        two is accepted - a Customer is one kind of legal party or the other, the Customer type
        follows from the identity rather than being the caller's fourth choice, and two parties may
        share a display name so a name decides nothing. Both identity fields are unique on the
        Site, so two concurrent creates cannot both succeed; when the loser's unique violation is
        the Site's validation refusal, the winner is read back by identity, verified against its own
        record (identity field and Customer type) and adopted rather than a second Customer being
        made.

        A create refused for any other reason propagates: an authentication, authorization, missing
        or malformed answer is not reinterpreted as a race, and only the Site's validation refusal
        (HTTP 417, the class a unique-index violation raises) may even be considered for adoption -
        the identity re-read then decides whether a winner actually exists.
        """
        name = _text(customer_name, "customer_name", "ensure_customer")
        organization = (crm_organization or "").strip()
        contact = (crm_contact or "").strip()
        if bool(organization) == bool(contact):
            raise AgencyRequestRefused(
                "ensure_customer",
                "a Customer is identified by exactly one legal CRM record: pass crm_organization "
                "for a Company Customer or crm_contact for an Individual Customer, never both and "
                "never neither",
            )
        if organization:
            expected_type = "Company"
            identity = organization
            identity_field = CUSTOMER_ORGANIZATION_FIELD
            find_by_identity = self.find_customer_by_organization
            self._require_customer_identity("ensure_customer")
        else:
            expected_type = "Individual"
            identity = contact
            identity_field = CUSTOMER_CONTACT_FIELD
            find_by_identity = self.find_customer_by_contact
            self._require_customer_contact_identity("ensure_customer")
        key = f"agency:customer:{'organization' if organization else 'contact'}:{identity}"
        existing = find_by_identity(identity)
        if existing:
            self._verify_customer_record(
                existing,
                identity_field=identity_field,
                identity=identity,
                expected_type=expected_type,
            )
            self._settle_reconciled(key, existing)
            return AgencyRecord(CUSTOMER, existing, created=False)
        self._authorize(AGENCY_READ_OPERATION)
        payload = {
            "customer_name": name,
            "customer_type": expected_type,
            "customer_group": customer_group,
            "territory": territory,
            identity_field: identity,
        }
        try:
            result = self._create_once(
                operation="ensure_customer",
                key=key,
                doctype=CUSTOMER,
                payload=payload,
                identity_keyed=True,
                find_existing=lambda: find_by_identity(identity),
            )
        except PermanentError as refusal:
            # Only the Site's validation refusal (HTTP 417) can be the other attempt winning the
            # unique-identity race. Authentication, authorization, not-found and malformed answers
            # are answers about this attempt, and they propagate untouched.
            if refusal.status_code != 417:
                raise
            adopted = find_by_identity(identity)
            if not adopted:
                raise
            self._verify_customer_record(
                adopted,
                identity_field=identity_field,
                identity=identity,
                expected_type=expected_type,
            )
            # The record the writer settled as failed described this attempt's create, which did
            # fail; the Customer it exists to ensure now exists and is verified, so the record is
            # completed with that outcome instead of tombstoning the identity.
            if self._idempotency is not None:
                self._idempotency.transition(
                    key,
                    expected=(OperationState.FAILED,),
                    state=OperationState.SUCCEEDED,
                    remote_ref=adopted,
                    detail="adopted the concurrent winner of the unique-identity race",
                )
            return AgencyRecord(CUSTOMER, adopted, created=False)
        self._verify_customer_record(
            result.remote_ref,
            identity_field=identity_field,
            identity=identity,
            expected_type=expected_type,
        )
        return AgencyRecord(CUSTOMER, result.remote_ref, created=result.created)

    def _settle_reconciled(self, key: str, adopted: str) -> None:
        """Complete a durable record whose outcome an identity re-read has now established.

        A record left `uncertain` by an attempt whose remote answer was lost is the one case where
        the same identity may already exist remotely. When the identity lookup finds a Customer and
        that Customer has been verified against its own record, the operation's outcome is known, so
        the record is completed with it rather than left blocked. A `pending` claim is another
        worker's in-flight attempt and is never touched here, and an already-succeeded record is
        left exactly as it is.
        """
        if self._idempotency is None:
            return
        record = self._idempotency.get(key)
        if record is None or record.state is OperationState.SUCCEEDED:
            return
        if record.state is OperationState.PENDING:
            return
        self._idempotency.transition(
            key,
            expected=(OperationState.UNCERTAIN, OperationState.FAILED),
            state=OperationState.SUCCEEDED,
            remote_ref=adopted,
            detail="reconciled by the legal identity and verified against its own record",
        )

    def _verify_customer_record(
        self,
        customer: str,
        *,
        identity_field: str,
        identity: str,
        expected_type: str,
    ) -> CustomerIdentityView:
        """Verify the Customer against its own record, or refuse.

        The verification every adoption goes through: the Customer must exist as a record (a missing
        one is a not-found refusal), its Customer type must be the kind its identity claims, and the
        matching identity field must carry exactly the identity that was asked for. A Customer is
        one kind of legal party, so a record whose identity field of the other kind is populated is
        refused rather than adopted with its conflicting field still on it. A name match
        proves nothing and is not consulted.
        """
        view = self.read_customer_identity(customer)
        if view.customer_type != expected_type:
            raise AgencyRequestRefused(
                "ensure_customer",
                f"customer {customer} is a {view.customer_type or 'blank'} Customer, not the "
                f"{expected_type} this CRM identity requires; refusing to adopt or create it as "
                "another kind of legal party",
            )
        opposite_field = (
            CUSTOMER_CONTACT_FIELD
            if identity_field == CUSTOMER_ORGANIZATION_FIELD
            else CUSTOMER_ORGANIZATION_FIELD
        )
        opposite = view.crm_contact if identity_field == CUSTOMER_ORGANIZATION_FIELD else view.crm_organization
        if opposite:
            raise AgencyRequestRefused(
                "ensure_customer",
                f"customer {customer} carries {opposite_field} {opposite!r} next to "
                f"{identity_field} {identity!r}; a Customer is identified by exactly one legal "
                "CRM record, and the conflicting field is not erased",
            )
        recorded = (
            view.crm_organization
            if identity_field == CUSTOMER_ORGANIZATION_FIELD
            else view.crm_contact
        )
        if recorded != identity:
            raise AgencyRequestRefused(
                "ensure_customer",
                f"customer {customer} records {identity_field} {recorded!r}, not {identity!r}; it "
                "is another legal party's Customer and is not adopted",
            )
        return view

    def read_customer_identity(self, customer: str) -> CustomerIdentityView:
        """The Customer's own record: its type, its CRM identity fields and its originating Deal.

        One GET, so a caller that verifies a Customer reads the record it is about to trust. A
        Customer that does not exist is a not-found error, never an empty identity.
        """
        name = _text(customer, "customer", "read_customer_identity")
        self._authorize(AGENCY_READ_OPERATION)
        document = self._transport.get_document(CUSTOMER, name)
        return CustomerIdentityView(
            name=str(document.get("name") or name),
            customer_type=str(document.get("customer_type") or ""),
            crm_organization=str(document.get(CUSTOMER_ORGANIZATION_FIELD) or ""),
            crm_contact=str(document.get(CUSTOMER_CONTACT_FIELD) or ""),
            crm_deal=str(document.get(CUSTOMER_DEAL_FIELD) or ""),
        )

    def native_crm_customer_creation_blocked(self) -> bool:
        """Whether the Site's native CRM Customer creation is blocked by ERPNext's own gate.

        Every native CRM path at the pinned revision funnels into
        `erpnext.crm.frappe_crm_api.create_customer`, whose first statement is
        `validate_frappe_crm_sync()`: it throws unless ERPNext's `CRM Settings
        .enable_frappe_crm_data_synchronization` is set. The check runs before the
        same-site shortcut, so it governs the Agency Site too. `True` means that gate
        is closed and no native path can create a Customer.

        The answer is fail-closed: a `CRM Settings` document without the field is a
        Site the platform cannot reason about, so it is refused rather than assumed
        safe. The platform never writes the setting; it only reads it.
        """
        self._authorize(AGENCY_READ_OPERATION)
        document = self._transport.get_document(
            ERPNEXT_CRM_SYNC_SETTINGS, ERPNEXT_CRM_SYNC_SETTINGS
        )
        if ERPNEXT_CRM_SYNC_FIELD not in document:
            raise AgencyRequestRefused(
                "native_crm_customer_creation_blocked",
                f"the Site's {ERPNEXT_CRM_SYNC_SETTINGS} does not carry "
                f"{ERPNEXT_CRM_SYNC_FIELD}, so the native Customer-creation gate cannot be read; "
                "the pinned ERPNext defines it, and a Site without it is refused rather than "
                "assumed safe",
            )
        return not bool(document[ERPNEXT_CRM_SYNC_FIELD])

    def customer_organization_identity_supported(self) -> bool:
        """Whether the Site's Customer carries the CRM Organization identity field.

        False only when the Site says the field is not there. A credential, permission, transient or
        malformed failure propagates from the probe, so a probe that could not be taken stops the
        caller instead of being read as "add a custom field".
        """
        return bool(self._transport.supports_field(CUSTOMER, CUSTOMER_ORGANIZATION_FIELD))

    def _require_customer_identity(self, operation: str) -> None:
        if not self.customer_organization_identity_supported():
            raise AgencyRequestRefused(
                operation,
                f"this Site's {CUSTOMER} has no {CUSTOMER_ORGANIZATION_FIELD} field, so a Customer "
                "cannot be identified by its CRM Organization. Add the unique custom field described "
                "in docs/integrations/erpnext.md before onboarding a customer",
            )

    def find_customer_by_organization(self, crm_organization: str) -> str | None:
        """The one Customer that belongs to this CRM Organization, or None.

        More than one is a refusal rather than a choice: the identity is supposed to be unique on the
        Site, and two Customers carrying one Organization is exactly the duplicate this exists to
        prevent. Neither is adopted.
        """
        organization = _text(crm_organization, "crm_organization", "find_customer_by_organization")
        self._require_customer_identity("find_customer_by_organization")
        self._authorize(AGENCY_READ_OPERATION)
        rows = read_complete(
            self._transport,
            doctype=CUSTOMER,
            filters=[[CUSTOMER_ORGANIZATION_FIELD, "=", organization]],
            fields=["name"],
            operation="find Customer by CRM Organization",
        )
        if not rows:
            return None
        if len(rows) > 1:
            raise AgencyRequestRefused(
                "find_customer_by_organization",
                f"{len(rows)} customers carry CRM Organization {organization!r}; the identity is not "
                "unique on this Site, so none of them is adopted",
            )
        name = rows[0].get("name")
        return str(name) if name else None

    def customer_contact_identity_supported(self) -> bool:
        """Whether the Site's Customer carries the CRM Contact identity field.

        False only when the Site says the field is not there. A credential, permission, transient or
        malformed failure propagates from the probe, so a probe that could not be taken stops the
        caller instead of being read as "add a custom field".
        """
        return bool(self._transport.supports_field(CUSTOMER, CUSTOMER_CONTACT_FIELD))

    def _require_customer_contact_identity(self, operation: str) -> None:
        if not self.customer_contact_identity_supported():
            raise AgencyRequestRefused(
                operation,
                f"this Site's {CUSTOMER} has no {CUSTOMER_CONTACT_FIELD} field, so an Individual "
                "Customer cannot be identified by its CRM Contact. Add the unique custom field "
                "described in docs/integrations/erpnext.md before onboarding an individual customer",
            )

    def find_customer_by_contact(self, crm_contact: str) -> str | None:
        """The one Individual Customer that belongs to this CRM Contact, or None.

        More than one is a refusal rather than a choice, exactly as for the Organization identity:
        the field is supposed to be unique on the Site, and two Customers carrying one Contact is
        the duplicate this exists to prevent. Neither is adopted.
        """
        contact = _text(crm_contact, "crm_contact", "find_customer_by_contact")
        self._require_customer_contact_identity("find_customer_by_contact")
        self._authorize(AGENCY_READ_OPERATION)
        rows = read_complete(
            self._transport,
            doctype=CUSTOMER,
            filters=[[CUSTOMER_CONTACT_FIELD, "=", contact]],
            fields=["name"],
            operation="find Customer by CRM Contact",
        )
        if not rows:
            return None
        if len(rows) > 1:
            raise AgencyRequestRefused(
                "find_customer_by_contact",
                f"{len(rows)} customers carry CRM Contact {contact!r}; the identity is not unique "
                "on this Site, so none of them is adopted",
            )
        name = rows[0].get("name")
        return str(name) if name else None

    def customer_contact_link(self, customer: str) -> str:
        """The CRM Contact this Customer records, or an empty string when it records none."""
        name = _text(customer, "customer", "customer_contact_link")
        self._require_customer_contact_identity("customer_contact_link")
        self._authorize(AGENCY_READ_OPERATION)
        document = self._transport.get_document(CUSTOMER, name)
        return str(document.get(CUSTOMER_CONTACT_FIELD) or "")

    def link_customer_contact(self, customer: str, crm_contact: str) -> str:
        """Record the CRM Contact identity on an Individual Customer that lacks one, once.

        Only an empty field is written. A Customer that already names another Contact is refused:
        rewriting it would move a person's legal identity, which is the thing this field exists to
        stop.
        """
        name = _text(customer, "customer", "link_customer_contact")
        contact = _text(crm_contact, "crm_contact", "link_customer_contact")
        self._require_customer_contact_identity("link_customer_contact")
        current = self.customer_contact_link(name)
        if current:
            if current != contact:
                raise AgencyRequestRefused(
                    "link_customer_contact",
                    f"customer {name} already records CRM Contact {current!r}; refusing to "
                    f"replace it with {contact!r}",
                )
            return name
        self._authorize(AGENCY_WRITE_OPERATION)
        self._transport.update_document(CUSTOMER, name, {CUSTOMER_CONTACT_FIELD: contact})
        verified = self.customer_contact_link(name)
        if verified != contact:
            raise AgencyRequestRefused(
                "link_customer_contact",
                f"the Site did not keep the CRM Contact on customer {name}: it reports {verified!r} "
                "after the write",
            )
        return name

    def find_customer_by_deal(self, deal: str) -> str | None:
        """The Customer that records this Deal as its origin, or None.

        This is the lookup upstream performs first (`Customer.crm_deal`). It matters here because a
        Customer created before the Organization identity field existed still carries its originating
        Deal, and adopting it is the difference between one Customer and two.
        """
        name = _text(deal, "deal", "find_customer_by_deal")
        if not self.customer_deal_link_supported():
            return None
        self._authorize(AGENCY_READ_OPERATION)
        rows = read_complete(
            self._transport,
            doctype=CUSTOMER,
            filters=[[CUSTOMER_DEAL_FIELD, "=", name]],
            fields=["name"],
            operation="find Customer by originating Deal",
        )
        if not rows:
            return None
        if len(rows) > 1:
            raise AgencyRequestRefused(
                "find_customer_by_deal",
                f"{len(rows)} customers record Deal {name!r} as their origin; none of them is adopted",
            )
        found = rows[0].get("name")
        return str(found) if found else None

    def customer_organization_link(self, customer: str) -> str:
        """The CRM Organization this Customer records, or an empty string when it records none."""
        name = _text(customer, "customer", "customer_organization_link")
        self._require_customer_identity("customer_organization_link")
        self._authorize(AGENCY_READ_OPERATION)
        document = self._transport.get_document(CUSTOMER, name)
        return str(document.get(CUSTOMER_ORGANIZATION_FIELD) or "")

    def link_customer_organization(self, customer: str, crm_organization: str) -> str:
        """Record the CRM Organization on a Customer that was created before the field existed.

        Only an empty field is written. A Customer that already names another Organization is refused:
        rewriting it would move a customer's identity, which is the thing this field exists to stop.
        """
        name = _text(customer, "customer", "link_customer_organization")
        organization = _text(crm_organization, "crm_organization", "link_customer_organization")
        self._require_customer_identity("link_customer_organization")
        current = self.customer_organization_link(name)
        if current:
            if current != organization:
                raise AgencyRequestRefused(
                    "link_customer_organization",
                    f"customer {name} already records CRM Organization {current!r}; refusing to "
                    f"replace it with {organization!r}",
                )
            return name
        self._authorize(AGENCY_WRITE_OPERATION)
        self._transport.update_document(
            CUSTOMER, name, {CUSTOMER_ORGANIZATION_FIELD: organization}
        )
        verified = self.customer_organization_link(name)
        if verified != organization:
            raise AgencyRequestRefused(
                "link_customer_organization",
                f"the Site did not keep the CRM Organization on customer {name}: it reports "
                f"{verified!r} after the write",
            )
        return name

    def customer_deal_link_supported(self) -> bool:
        """Whether the Site's Customer carries the CRM's `crm_deal` field.

        A Site without it cannot record which Deal a Customer came from, and the platform does not
        invent the field: the answer decides whether that link is written or reported as absent.
        """
        return bool(self._transport.supports_field(CUSTOMER, CUSTOMER_DEAL_FIELD))

    def customer_deal_link(self, customer: str) -> str:
        """The Deal this Customer records as its origin, or an empty string when it records none."""
        name = _text(customer, "customer", "customer_deal_link")
        self._authorize(AGENCY_READ_OPERATION)
        document = self._transport.get_document(CUSTOMER, name)
        return str(document.get(CUSTOMER_DEAL_FIELD) or "")

    def claim_customer_origin(self, customer: str, deal: str) -> CustomerOriginClaim:
        """Establish the originating Deal on a Customer once, atomically, or adopt the winner.

        The origin is immutable once assigned, so this is not a pre-read followed by a PUT - two
        concurrent provisioning requests for one legal identity would both read an empty field and
        each overwrite the other's origin. It is one Site-side transaction that locks the Customer
        row, writes the field only when it is empty, and answers with the persisted value: this
        request's Deal when it established the origin, the Deal a concurrent request committed
        first when it lost the race, or the origin an earlier run already established on a repeat.
        The caller verifies the returned origin independently; this method decides nothing about
        identity.

        A Site without the staging extension's endpoint is refused: the origin is never assigned
        through a fallback that could lose a race. A timeout is the one outcome whose answer was
        lost rather than decided, and it is reconciled before anything is repeated: the persisted
        field is read, and a claim that is still empty is claimed once more - a conditional
        operation that cannot double-assign, which is the only reason a repeat is safe. A timeout
        on that attempt propagates, and so does every definitive refusal.
        """
        name = _text(customer, "customer", "claim_customer_origin")
        deal_name = _text(deal, "deal", "claim_customer_origin")
        if not self.customer_deal_link_supported():
            raise AgencyRequestRefused(
                "claim_customer_origin",
                f"this Site's {CUSTOMER} has no {CUSTOMER_DEAL_FIELD} field, so the originating "
                "Deal cannot be recorded; see docs/integrations/frappe-crm.md",
            )
        try:
            result = self._claim_origin_once(name, deal_name)
        except TransientError:
            # The claim's outcome is unknown: it may have been applied and lost only its answer.
            # Reconciliation reads the persisted field before anything is repeated.
            persisted = self.customer_deal_link(name)
            if persisted:
                return CustomerOriginClaim(
                    customer=name,
                    origin=persisted,
                    claimed=persisted == deal_name,
                )
            # The field is still empty, so the timeout lost the write, not just the answer. One
            # more claim is safe because the operation itself refuses to overwrite; a second
            # timeout propagates instead of being repeated blindly.
            result = self._claim_origin_once(name, deal_name)
        return CustomerOriginClaim(
            customer=name,
            origin=str(result["crm_deal"]),
            claimed=bool(result["claimed"]),
        )

    def _claim_origin_once(self, customer: str, deal: str) -> dict[str, Any]:
        return self._transport.claim_customer_origin(customer, deal)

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

    # -- list reads ------------------------------------------------------
    def list_page(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str],
        limit: int,
        limit_start: int = 0,
        order_by: str = "name asc",
    ) -> list[dict[str, Any]]:
        """One page of agency rows. Ordinary pagination: it makes no claim about the rest.

        This is the read for a caller that genuinely needs a bounded page - a screen, a preview, the
        first match it can name. A caller that decides something from the set as a whole needs
        `list_complete` instead, because a page cannot tell it whether the set was complete.
        """
        if not fields:
            raise AgencyRequestRefused(f"list {doctype}", "a list read must name the fields it needs")
        if limit < 1:
            raise AgencyRequestRefused(f"list {doctype}", "a page must ask for at least one row")
        if limit_start < 0:
            raise AgencyRequestRefused(f"list {doctype}", "a page cannot start before the first row")
        self._authorize(AGENCY_READ_OPERATION)
        return [
            dict(row)
            for row in self._transport.find_documents(
                doctype,
                filters,
                fields=list(fields),
                limit=limit,
                limit_start=limit_start,
                order_by=order_by,
            )
        ]

    def list_complete(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Every matching agency row, or a refusal. Never part of the set.

        `read_complete` delegates to one named Site-side POST endpoint. The Site evaluates Frappe's
        permission-aware list query once, bounded to 501 rows, and refuses overflow. The transport
        supplies its Company filter for Company-scoped DocTypes; it never constructs a complete set
        from separate count/page requests or re-evaluates permissions across pages.
        """
        self._authorize(AGENCY_READ_OPERATION)
        resolved = list(fields or ("name",))
        if doctype in AGENCY_COMPANY_SCOPED_DOCTYPES and "company" not in resolved:
            # Company-scoped rows must be attributable to the transport's independently bound Company.
            resolved.append("company")
        return read_complete(
            self._transport,
            doctype=doctype,
            filters=list(filters),
            fields=resolved,
            operation=f"list {doctype}",
        )

    # -- readiness -------------------------------------------------------
    def doctype_probes(self) -> tuple[Any, ...]:
        """Every agency DocType with the reason it is or is not readable."""
        return tuple(
            self._transport.probe_doctype(doctype) for doctype in AGENCY_REQUIRED_DOCTYPES
        )

    def missing_doctypes(self) -> tuple[str, ...]:
        """The agency DocTypes this credential cannot read on this Site."""
        return tuple(probe.doctype for probe in self.doctype_probes() if not probe.available)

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

        A `limit=1` read answers "is there at least one" and this pre-read needs "which one", so the
        read is complete: every matching row is read, each is Company-checked, and more than one match
        is refused rather than resolved by the Site's ordering. Adopting one of several candidates is
        how a duplicate customer or project becomes permanent.
        """
        rows = read_complete(
            self._transport,
            doctype=doctype,
            filters=list(filters),
            fields=["name", "company"] if company else ["name"],
            operation=f"find {doctype}",
        )
        if not rows:
            return None
        if company:
            for row in rows:
                if str(row.get("company") or "") != company:
                    raise AgencyRequestRefused(
                        f"find {doctype}",
                        f"the {doctype} the Site returned is not in the agency's Company {company!r}",
                    )
        if len(rows) > 1:
            raise AgencyRequestRefused(
                f"find {doctype}",
                f"{len(rows)} {doctype} records match this pre-read; the platform cannot tell which "
                "one it meant, so none is adopted",
            )
        name = rows[0].get("name")
        return str(name) if name else None


__all__ = [
    "AGENCY_COMPANY_SCOPED_DOCTYPES",
    "AGENCY_LIST_MAX_ROWS",
    "AGENCY_OPERATION_KEY_FIELD",
    "AGENCY_READ_OPERATION",
    "AGENCY_READ_ONLY_DOCTYPES",
    "AGENCY_REQUIRED_DOCTYPES",
    "AGENCY_WRITE_OPERATION",
    "AgencyErpNext",
    "AgencyRecord",
    "AgencyRequestRefused",
    "AgencySiteTransport",
    "CONDITIONAL_UPDATE_FIELDS",
    "CONDITIONAL_UPDATE_METHOD",
    "CONDITIONAL_UPDATE_PATH",
    "CUSTOMER",
    "CUSTOMER_CONTACT_FIELD",
    "CUSTOMER_DEAL_FIELD",
    "CUSTOMER_ORIGIN_CLAIM_METHOD",
    "CUSTOMER_ORIGIN_CLAIM_PATH",
    "CUSTOMER_ORGANIZATION_FIELD",
    "CustomerIdentityView",
    "CustomerOriginClaim",
    "ERPNEXT_CRM_SYNC_FIELD",
    "ERPNEXT_CRM_SYNC_SETTINGS",
    "PAYMENT_ENTRY",
    "PROJECT",
    "ResultIncomplete",
    "QUOTATION",
    "SALES_INVOICE",
    "TASK",
    "TIMESHEET",
]
