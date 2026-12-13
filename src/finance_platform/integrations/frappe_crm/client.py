"""Frappe CRM: the agency's sales CRM, over the Frappe REST API.

CRM is an app on the agency's own Frappe Site, not on a customer Site, so every operation here is an
agency-internal one: it never carries a customer scope, and holding it grants nothing on any
customer's ERPNext. The boundary is enforced, not assumed: every method authorizes `crm.read_record`
or `crm.write_record` against the agency authorizer before it builds a request, and the client has no
submit path at all.

The operations are typed and purpose-specific on purpose. There is no generic "write any DocType"
call: a caller can create or update a lead, ensure an organization, and read a deal, and nothing
else. Field names and their required-ness are taken from the pinned DocTypes (see
docs/integrations/frappe-crm.md), and a status is never invented: the caller supplies one, because
`status` is a Link to a table the Site defines.

**Deal identity.** An organization plus a status is not an identity: one customer can have two
opportunities at the same stage. A Deal is identified by the platform's own opportunity identifier,
which is stored on the Deal in a custom field the deployment must add
(`platform_opportunity_id`, see docs/integrations/frappe-crm.md). The client checks that the Site can
carry it (`deal_identity_supported`) and refuses to create a Deal it could not find again, rather than
falling back to "the newest deal for this organization with this status". The legacy
organization-and-status lookup survives only as a diagnostic read, paginated, and is never used to
decide identity.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence, cast

from finance_platform.domain.idempotency import (
    IdempotencyStore,
    IdempotencyStoreUnavailable,
    IdempotentWriter,
    WriteResult,
)
import httpx

from finance_platform.integrations.base import MalformedResponse, PermanentError
from finance_platform.integrations.frappe.client import (
    DoctypeProbe,
    FrappeClient,
    normalise_url,
    resource_route,
)
from finance_platform.security.authorization import (
    AgencyAuthorizer,
    AgencyContext,
    DenyAllAuthorizer,
    OperationAuthorizer,
)
from finance_platform.security.context import ActorContext

#: The DocTypes this adapter needs. A Site missing one is not ready for CRM operations.
CRM_LEAD = "CRM Lead"
CRM_DEAL = "CRM Deal"
CRM_ORGANIZATION = "CRM Organization"
CRM_CONTACT = "Contact"
CRM_LEAD_STATUS = "CRM Lead Status"
CRM_DEAL_STATUS = "CRM Deal Status"

#: The CRM's ERPNext integration settings, a Single DocType. It is read through its own resource route
#: (`/api/resource/ERPNext CRM Settings/ERPNext CRM Settings`, which Frappe serves as
#: `frappe.get_doc(doctype, doctype)` behind a read-permission check), never through an RPC method: the
#: client's no-RPC rule is not opened to read one setting.
CRM_SETTINGS = "ERPNext CRM Settings"

CRM_REQUIRED_DOCTYPES: tuple[str, ...] = (
    CRM_ORGANIZATION,
    CRM_LEAD,
    CRM_DEAL,
    CRM_CONTACT,
    CRM_LEAD_STATUS,
    CRM_DEAL_STATUS,
)

#: The custom field that carries the platform's opportunity identifier. Not part of stock Frappe
#: CRM: the deployment adds it, and this client refuses a Deal create when the Site does not have it.
DEAL_IDENTITY_FIELD = "platform_opportunity_id"

#: The custom field that makes an uncertain create reconcilable on the remote side.
CRM_OPERATION_KEY_FIELD = "platform_operation_key"

#: The custom field Frappe CRM adds to a Deal when its ERPNext integration is enabled: the ERPNext
#: Customer that Deal belongs to. Upstream reads it in `get_local_customer()` before it creates a
#: Customer, which is why a Deal carrying it is a Deal whose Sales Order and Quotation paths reuse the
#: platform's Customer instead of creating a second one.
ERP_NEXT_CUSTOMER_FIELD = "erpnext_customer"

CRM_READ_OPERATION = "crm.read_record"
CRM_WRITE_OPERATION = "crm.write_record"

#: How many pages the diagnostic lookup will walk before it stops. It is a diagnostic, not an
#: identity path, so a bound is the honest thing to publish.
DIAGNOSTIC_PAGE_SIZE = 100
DIAGNOSTIC_MAX_PAGES = 20

#: The only lead fields this adapter will write. Anything else is refused, so a caller cannot rewrite
#: `converted` or any other field the CRM owns.
LEAD_WRITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "first_name",
        "last_name",
        "email",
        "mobile_no",
        "organization",
        "source",
        "industry",
        "job_title",
        "website",
        "status",
        "lead_owner",
        "lost_reason",
        "lost_notes",
    }
)

#: The only Deal fields this adapter writes. `ensure_deal` builds exactly these, and the custom
#: fields the deployment adds for identity and idempotency. A direct write of any other field is
#: refused at the request boundary, not only in the typed method.
DEAL_WRITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "organization",
        "status",
        "lead",
        "deal_owner",
        "expected_deal_value",
        "expected_closure_date",
        "currency",
        DEAL_IDENTITY_FIELD,
    }
)

#: The query parameters each CRM route may carry. Declared here rather than shared with the agency
#: transport: a parameter one boundary needs must never silently widen the other.
CRM_ROUTE_PARAMS: dict[str, frozenset[str]] = {
    "list": frozenset({"filters", "fields", "limit_page_length", "limit_start", "order_by"}),
    "count": frozenset({"filters"}),
    "get": frozenset(),
    "create": frozenset(),
    "update": frozenset(),
}


#: The write policy, per DocType and per operation: the only fields that operation may carry.
#:
#: It is default-deny in both directions. A DocType with no entry here cannot be written at all, and a
#: DocType with an entry but no key for an operation cannot be written that way. "No policy" is never
#: read as "no limits": a future CRM DocType, or a new operation on an existing one, is refused until
#: somebody decides what it may write and says so here.
#:
#: The typed operations are the source of this table, not the other way round: `ensure_organization`
#: sends `organization_name`, `ensure_lead` sends the lead fields, `ensure_deal` sends the deal fields,
#: and `update_lead` updates the lead fields. There is no typed update for an organization or a deal,
#: so neither may be updated through this client at all.
CRM_WRITE_POLICY: dict[str, dict[str, frozenset[str]]] = {
    CRM_ORGANIZATION: {"create": frozenset({"organization_name"})},
    CRM_LEAD: {"create": LEAD_WRITABLE_FIELDS, "update": LEAD_WRITABLE_FIELDS},
    # A Deal is created with its commercial fields and updated in exactly one way: the link to the
    # ERPNext Customer that belongs to its organization. Nothing else on a Deal is updatable through
    # this client, so the link is the only thing `link_customer` can change and a caller cannot use it
    # to rewrite the Deal's commercial terms.
    CRM_DEAL: {
        "create": DEAL_WRITABLE_FIELDS,
        "update": frozenset({ERP_NEXT_CUSTOMER_FIELD}),
    },
}

#: The fields a create may carry on top of its policy, per DocType: the idempotency key, and only for
#: the creation flows that actually run through the durable writer. It is not a general permission,
#: it is never allowed on an update, and a DocType that has no entry gets none.
CRM_CREATE_ONLY_FIELDS: dict[str, frozenset[str]] = {
    CRM_ORGANIZATION: frozenset({CRM_OPERATION_KEY_FIELD}),
    CRM_LEAD: frozenset({CRM_OPERATION_KEY_FIELD}),
    CRM_DEAL: frozenset({CRM_OPERATION_KEY_FIELD}),
}

LEAD_FIELDS: tuple[str, ...] = (
    "name",
    "first_name",
    "last_name",
    "email",
    "organization",
    "status",
    "converted",
    "source",
)

DEAL_FIELDS: tuple[str, ...] = (
    "name",
    "organization",
    "organization_name",
    "status",
    "lead",
    "deal_owner",
    "expected_deal_value",
    "expected_closure_date",
    "currency",
    DEAL_IDENTITY_FIELD,
    ERP_NEXT_CUSTOMER_FIELD,
)


@dataclass(frozen=True)
class CrmSettings:
    """The CRM app's own integration settings, `ERPNext CRM Settings`.

    These three say when the CRM *tries* to create a Customer of its own: the
    `create_customer_on_status_change` checkbox gates one path (the Deal status-change hook), while
    the Sales Order and Quotation paths consult `enabled` alone, whatever the checkbox says - read
    at the pinned revision. `is_erpnext_in_different_site` decides whether the CRM talks to this
    Site or a remote one, and the platform's links only mean anything on the same Site.

    The supported shape below is necessary for the platform to be the only creation authority, and
    it is not sufficient on its own: the create itself is blocked by ERPNext's own
    `CRM Settings.enable_frappe_crm_data_synchronization` gate, which the agency ERPNext adapter
    reads (`native_crm_customer_creation_blocked`). A caller that needs the whole answer asks both.
    """

    enabled: bool
    create_customer_on_status_change: bool
    is_erpnext_in_different_site: bool

    def supports_platform_customer_creation(self) -> bool:
        """Whether the CRM app's own settings are in the shape the platform requires.

        The Deal status-change hook must be off, the integration must be enabled and the apps must
        share one Site. This is the CRM-app half of the single-authority configuration; the
        ERPNext-side gate is verified separately, because the Sales Order and Quotation paths do
        not consult `create_customer_on_status_change` at all.
        """
        return (
            self.enabled
            and not self.create_customer_on_status_change
            and not self.is_erpnext_in_different_site
        )

    def refusal(self) -> str:
        """Why the settings are not the supported shape, naming the setting that has to change."""
        problems: list[str] = []
        if not self.enabled:
            problems.append("ERPNext CRM Settings is not enabled")
        if self.create_customer_on_status_change:
            problems.append(
                "create_customer_on_status_change is enabled, so the CRM creates a Customer from a "
                "Deal on its own status-change hook"
            )
        if self.is_erpnext_in_different_site:
            problems.append(
                "is_erpnext_in_different_site is set, so the CRM talks to another Site and the "
                "platform's links on this one do not apply"
            )
        return "; ".join(problems) or "the ERPNext CRM Settings are not the supported shape"


class CrmRequestRefused(PermanentError):
    """The call was refused before any request: the input cannot be sent honestly."""

    def __init__(self, operation: str, message: str) -> None:
        super().__init__("frappe_crm", operation, message)


class CrmCapabilityUnavailable(CrmRequestRefused):
    """The Site cannot carry the identity the operation needs, so the operation is refused."""


@dataclass(frozen=True)
class CrmOrganization:
    name: str
    created: bool


@dataclass(frozen=True)
class CrmLead:
    name: str
    email: str
    status: str
    organization: str
    converted: bool
    created: bool


@dataclass(frozen=True)
class CrmDealContact:
    """One row of a Deal's `CRM Contacts` child table, as the pinned DocType defines it.

    `contact` is the framework `Contact` document's name - the record, not the person's display name.
    `is_primary` marks the row upstream's own `get_primary_contact` would choose. The fetched
    `full_name` and `email` are display values and never identities.
    """

    contact: str
    is_primary: bool
    full_name: str = ""
    email: str = ""


@dataclass(frozen=True)
class CrmContact:
    """A CRM contact, read from the framework `Contact` DocType the CRM app extends.

    The name is the identity; the names and the email address are display values the platform uses
    for the Customer's display name and nothing else.
    """

    name: str
    first_name: str = ""
    last_name: str = ""
    primary_email: str = ""


@dataclass(frozen=True)
class CrmDeal:
    name: str
    organization: str
    status: str
    deal_value: str
    expected_closure_date: str
    opportunity_id: str = ""
    erpnext_customer: str = ""
    contacts: tuple[CrmDealContact, ...] = ()


def _text(value: object, label: str, operation: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CrmRequestRefused(operation, f"{label} is required and must be non-empty text")
    return value.strip()


class FrappeCrmClient(FrappeClient):
    service = "frappe_crm"

    #: CRM reads and writes are agency-internal operations, and a CRM client has no submit path.
    READ_OPERATION = CRM_READ_OPERATION
    WRITE_OPERATION = CRM_WRITE_OPERATION
    GL_READ_OPERATION = CRM_READ_OPERATION
    SUBMIT_OPERATION = None

    def __init__(
        self,
        base_url: str,
        *,
        api_key: Any,
        api_secret: Any,
        site: str = "",
        company: str = "",
        actor: ActorContext | None = None,
        authorizer: OperationAuthorizer | None = None,
        idempotency: IdempotencyStore | None = None,
        **kw: Any,
    ) -> None:
        if authorizer is not None:
            if not isinstance(authorizer, AgencyAuthorizer):
                raise CrmRequestRefused(
                    "__init__", "a CRM client requires an agency authorization boundary"
                )
            resolved: OperationAuthorizer = authorizer
        elif actor is not None and site and company:
            resolved = AgencyAuthorizer(
                AgencyContext(actor=actor, site=site, company=company)
            )
        else:
            resolved = DenyAllAuthorizer(
                "the CRM client was constructed without an agency authorization boundary"
            )
        if site and normalise_url(site) != normalise_url(base_url):
            raise CrmRequestRefused(
                "__init__",
                f"the CRM client talks to {base_url!r} but its authority names {site!r}",
            )
        super().__init__(
            base_url,
            api_key=api_key,
            api_secret=api_secret,
            authorizer=resolved,
            **kw,
        )
        self._idempotency = idempotency
        self._writer = IdempotentWriter(store=idempotency) if idempotency is not None else None

    #: The DocTypes the CRM operations need. A request for anything else never leaves this client.
    #: The CRM DocTypes this client may touch. `ERPNext CRM Settings` is here because the platform must
    #: know whether the CRM's own customer-creation hook is enabled; it has no write policy, so it stays
    #: read-only through this client.
    ALLOWED_DOCTYPES = (*CRM_REQUIRED_DOCTYPES, CRM_SETTINGS)
    #: The operation-specific write policy, and the create-only allowance that goes with it.
    WRITE_POLICY = CRM_WRITE_POLICY
    CREATE_ONLY_FIELDS = CRM_CREATE_ONLY_FIELDS
    #: The query parameters each route may carry. A parameter the client cannot reason about - such
    #: as `or_filters`, which is a filter dialect no check here sees - is refused, not forwarded.
    ALLOWED_PARAMS = CRM_ROUTE_PARAMS

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any | None = None,
        **kw: Any,
    ) -> httpx.Response:
        """Send one request for the agency's CRM, or refuse it.

        The operations above are purpose-specific, but this client inherits generic reads and writes
        from the Frappe client, so the DocType boundary has to be enforced where the request is sent
        rather than only in the methods this class happens to define. Only the CRM DocTypes' resource
        routes and their v2 count exist here: no `/api/method/...` RPC, no submit route, no other
        DocType, and no parameter this client does not understand.
        """
        route = resource_route(method, path)
        if route is None:
            raise CrmRequestRefused(
                f"{method} {path}",
                "the CRM client reaches only the CRM DocTypes' resource routes and their v2 count: "
                "no RPC, no submit route, and no other DocType",
            )
        doctype = route.doctype
        operation = f"{route.operation} {doctype}"
        # Authorization at the boundary: the typed operations authorize too, and this is the same
        # authority checked again where the request is actually built, so a direct call to this
        # method is authorized exactly as a typed call is.
        self.authorize_route(route)
        if doctype not in self.ALLOWED_DOCTYPES:
            raise CrmRequestRefused(
                operation,
                f"{doctype!r} is not one of the CRM DocTypes this client may touch",
            )
        unknown = set(params or {}) - self.ALLOWED_PARAMS[route.operation]
        if unknown:
            raise CrmRequestRefused(
                operation,
                f"the CRM client does not send {sorted(unknown)}: a parameter it does not understand "
                "is one it cannot keep inside its own records",
            )
        if route.operation in {"create", "update"}:
            self._check_write_policy(doctype, route.operation, json)
        return super().request(method, path, params=params, json=json, **kw)

    def ensure_authorizer(
        self, authorizer: OperationAuthorizer, *, allow_same_authority: bool = True
    ) -> None:
        """Only an agency boundary may drive the CRM client. `DenyAll` is the unbound state."""
        if not isinstance(authorizer, (AgencyAuthorizer, DenyAllAuthorizer)):
            raise CrmRequestRefused(
                "bind authorizer",
                "this client belongs to the agency's CRM; a non-agency authorization boundary "
                "cannot be bound to it",
            )
        super().ensure_authorizer(authorizer, allow_same_authority=allow_same_authority)

    def _check_write_policy(self, doctype: str, operation: str, payload: object) -> None:
        """The fields this operation may carry on this DocType, or a refusal.

        A missing DocType, a missing operation or an empty allowlist is a refusal, never "no limits":
        the policy is a list of what the platform writes, not a list of what it must not.
        """
        label = f"{operation} {doctype}"
        policy = self.WRITE_POLICY.get(doctype)
        if policy is None:
            raise CrmRequestRefused(
                label,
                f"the platform does not write {doctype}: it has no declared write policy, and an "
                "absent policy is a refusal rather than permission",
            )
        allowed = policy.get(operation)
        if allowed is None:
            raise CrmRequestRefused(
                label,
                f"the platform does not {operation} a {doctype}: only "
                + ", ".join(sorted(policy))
                + " is supported on it",
            )
        if not allowed:
            # An empty allowlist is a refusal, not a permission that happens to permit nothing: with
            # an empty payload it would let a write through, and the create-only allowance below
            # would make it look non-empty for a payload that carried only that field.
            raise CrmRequestRefused(
                label,
                f"the platform does not {operation} a {doctype}: its {operation} policy allows no "
                "fields, and an empty allowlist is a refusal rather than permission",
            )
        if not isinstance(payload, Mapping):
            raise CrmRequestRefused(label, "a write must carry an object payload")
        if operation == "create":
            # Only a create, and only the fields declared for this DocType: an allowance never
            # rescues an empty policy, because the empty policy is refused above.
            allowed = allowed | self.CREATE_ONLY_FIELDS.get(doctype, frozenset())
        refused = sorted(set(cast("Mapping[str, Any]", payload)) - allowed)
        if refused:
            # The typed operations restrict which fields the platform may write (a lead's
            # `converted`, for one). An inherited generic write would otherwise skip that.
            raise CrmRequestRefused(
                label, "the platform may not write " + ", ".join(refused) + f" on a {doctype}"
            )

    # -- helpers ---------------------------------------------------------
    def _writer_or_refuse(self, operation: str) -> IdempotentWriter:
        if self._writer is None:
            raise IdempotencyStoreUnavailable(
                f"{operation} requires a durable idempotency store; none was configured, so the "
                "write is refused rather than performed without a record"
            )
        return self._writer

    def _create_once(
        self,
        *,
        operation: str,
        key: str,
        doctype: str,
        payload: Mapping[str, Any],
        find_existing: Callable[[], str | None] | None,
        reconcile: Callable[[], str | None] | None,
        identity_keyed: bool = False,
    ) -> WriteResult:
        writer = self._writer_or_refuse(operation)
        document = dict(payload)
        if self.supports_field(doctype, CRM_OPERATION_KEY_FIELD):
            document[CRM_OPERATION_KEY_FIELD] = key
        return writer.write(
            key=key,
            operation=f"frappe_crm.{operation}",
            payload=dict(payload),
            fingerprint_payload={"identity": key} if identity_keyed else None,
            create=lambda: str(self.create_document(doctype, document).get("name") or ""),
            find_existing=find_existing,
            reconcile=reconcile,
        )

    # -- organizations ---------------------------------------------------
    def ensure_organization(self, organization_name: str) -> CrmOrganization:
        """Return the organization, creating it once. `CRM Organization` is autonamed by its name."""
        name = _text(organization_name, "organization_name", "ensure_organization")
        result = self._create_once(
            operation="ensure_organization",
            key=f"crm:organization:{name}",
            identity_keyed=True,
            doctype=CRM_ORGANIZATION,
            payload={"organization_name": name},
            find_existing=lambda: self._first_name(
                CRM_ORGANIZATION, [["organization_name", "=", name]]
            ),
            reconcile=lambda: self._find_by_operation_key(CRM_ORGANIZATION, f"crm:organization:{name}"),
        )
        if not result.remote_ref:
            raise CrmRequestRefused(
                "ensure_organization", "the Site did not return a name for the organization"
            )
        return CrmOrganization(name=result.remote_ref, created=result.created)

    # -- leads -----------------------------------------------------------
    def get_lead(self, name: str) -> CrmLead:
        document = self.get_document(CRM_LEAD, _text(name, "lead name", "get_lead"))
        return _lead(document, created=False)

    def find_lead_by_email(self, email: str) -> CrmLead | None:
        address = _text(email, "email", "find_lead_by_email")
        rows = self.find_documents(
            CRM_LEAD, [["email", "=", address]], fields=list(LEAD_FIELDS), limit=1
        )
        return _lead(rows[0], created=False) if rows else None

    def ensure_lead(
        self,
        *,
        email: str,
        first_name: str,
        status: str,
        organization: str = "",
        last_name: str = "",
        source: str = "",
        job_title: str = "",
        mobile_no: str = "",
        website: str = "",
        lead_owner: str = "",
    ) -> CrmLead:
        """Create the lead for this email address once; a replay returns the existing lead.

        The email address is the platform's identity for a lead. The pre-read adopts a lead that is
        already there, and the durable record makes the create safe to retry: the CRM does not
        enforce uniqueness on `email`, so a concurrent create would otherwise produce a second lead.
        """
        address = _text(email, "email", "ensure_lead")
        if "@" not in address:
            raise CrmRequestRefused("ensure_lead", f"{address!r} is not an email address")
        first = _text(first_name, "first_name", "ensure_lead")
        state = _text(status, "status", "ensure_lead")

        payload = {
            "email": address,
            "first_name": first,
            "last_name": last_name,
            "status": state,
            "organization": organization,
            "source": source,
            "job_title": job_title,
            "mobile_no": mobile_no,
            "website": website,
            "lead_owner": lead_owner,
        }
        result = self._create_once(
            operation="ensure_lead",
            key=f"crm:lead:{address.lower()}",
            identity_keyed=True,
            doctype=CRM_LEAD,
            payload=payload,
            find_existing=lambda: self._first_name(CRM_LEAD, [["email", "=", address]]),
            reconcile=lambda: self._find_by_operation_key(CRM_LEAD, f"crm:lead:{address.lower()}"),
        )
        if not result.remote_ref:
            raise CrmRequestRefused("ensure_lead", "the Site did not return a name for the lead")
        document = self.get_document(CRM_LEAD, result.remote_ref)
        return _lead(document, created=result.created)

    def update_lead(self, name: str, changes: Mapping[str, Any]) -> CrmLead:
        """Update only the fields the platform may write, and only the ones it was given."""
        lead = _text(name, "lead name", "update_lead")
        unknown = sorted(set(changes) - LEAD_WRITABLE_FIELDS)
        if unknown:
            raise CrmRequestRefused(
                "update_lead",
                "the platform may not write " + ", ".join(unknown) + " on a CRM lead",
            )
        if not changes:
            raise CrmRequestRefused("update_lead", "no changes were supplied")
        document = self.update_document(CRM_LEAD, lead, dict(changes))
        return _lead(document, created=False)

    # -- deals -----------------------------------------------------------
    def get_deal(self, name: str) -> CrmDeal:
        document = self.get_document(CRM_DEAL, _text(name, "deal name", "get_deal"))
        return _deal(document)

    def get_contact(self, name: str) -> CrmContact:
        """Read one CRM contact through its own resource route.

        `Contact` is the framework DocType the CRM app extends, and it is already inside this
        client's read boundary. The document's *name* is the platform's identity for an individual
        legal customer; `first_name` and `last_name` are display values. A Contact that does not
        exist is a not-found error, never an empty identity: a Deal's primary contact row that
        points at no Contact record is a broken reference, and the caller refuses rather than
        inventing the person.
        """
        document = self.get_document(CRM_CONTACT, _text(name, "contact name", "get_contact"))
        primary_email = ""
        raw_rows: object = document.get("email_ids")
        if isinstance(raw_rows, list):
            for row in cast("list[object]", raw_rows):
                if not isinstance(row, Mapping):
                    raise MalformedResponse(
                        self.service,
                        "get_contact",
                        f"the Contact {name!r} carries an email row that is not an object",
                    )
                entry = cast("Mapping[str, Any]", row)
                if entry.get("is_primary"):
                    primary_email = str(entry.get("email_id") or "")
                    break
        return CrmContact(
            name=str(document.get("name") or ""),
            first_name=str(document.get("first_name") or ""),
            last_name=str(document.get("last_name") or ""),
            primary_email=primary_email,
        )

    def erpnext_crm_settings(self) -> CrmSettings:
        """Read the CRM's ERPNext integration settings from its own resource route."""
        document = self.get_document(CRM_SETTINGS, CRM_SETTINGS)
        return CrmSettings(
            enabled=bool(document.get("enabled")),
            create_customer_on_status_change=bool(document.get("create_customer_on_status_change")),
            is_erpnext_in_different_site=bool(document.get("is_erpnext_in_different_site")),
        )

    def link_customer(self, deal: str, customer: str) -> CrmDeal:
        """Point a Deal at the ERPNext Customer that belongs to its organization, once.

        The link is what makes the platform's Customer the only one: upstream's `get_local_customer`
        reads `Customer.crm_deal` and then this field, and only when both are empty does the CRM
        create a Customer of its own. Writing it here, before any Quotation or Sales Order exists for
        the Deal, is what keeps the CRM's Sales Order path on the platform's Customer.

        A Deal that already names a Customer is returned unchanged, and a Deal that names a different
        Customer is refused: a silent overwrite is a customer attached to the wrong deal.
        """
        name = _text(deal, "deal", "link_customer")
        customer_name = _text(customer, "customer", "link_customer")
        current = self.get_deal(name)
        if current.erpnext_customer:
            if current.erpnext_customer != customer_name:
                raise CrmRequestRefused(
                    "link_customer",
                    f"deal {name} already names ERPNext Customer {current.erpnext_customer!r}; "
                    f"refusing to replace it with {customer_name!r}",
                )
            return current
        self.update_document(CRM_DEAL, name, {ERP_NEXT_CUSTOMER_FIELD: customer_name})
        verified = self.get_deal(name)
        if verified.erpnext_customer != customer_name:
            raise CrmRequestRefused(
                "link_customer",
                f"the Site did not keep the Customer link on deal {name}: it reports "
                f"{verified.erpnext_customer!r} after the write",
            )
        return verified

    def deal_identity_supported(self) -> bool:
        """Whether this Site can store and query the platform's opportunity identifier."""
        return bool(self.supports_field(CRM_DEAL, DEAL_IDENTITY_FIELD))

    def find_deal_by_opportunity(self, opportunity_id: str) -> CrmDeal | None:
        """The one Deal that carries this opportunity identifier, or None."""
        identity = _text(opportunity_id, "external_opportunity_id", "find_deal_by_opportunity")
        if not self.deal_identity_supported():
            raise CrmCapabilityUnavailable(
                "find_deal_by_opportunity",
                f"this Site has no {DEAL_IDENTITY_FIELD} field on {CRM_DEAL}, so a Deal cannot be "
                "identified; see docs/integrations/frappe-crm.md for the required custom field",
            )
        rows = self.find_documents(
            CRM_DEAL,
            [[DEAL_IDENTITY_FIELD, "=", identity]],
            fields=list(DEAL_FIELDS),
            limit=2,
        )
        if len(rows) > 1:
            raise CrmRequestRefused(
                "find_deal_by_opportunity",
                f"{len(rows)} deals carry opportunity {identity!r}; identity is not unique on this "
                "Site and cannot be resolved",
            )
        return _deal(rows[0]) if rows else None

    def find_deals_for_organization(
        self, organization: str, *, max_pages: int = DIAGNOSTIC_MAX_PAGES
    ) -> list[CrmDeal]:
        """Every Deal for the organization, paged. Diagnostic only: never an identity path.

        The earlier version read the latest 50 and called that the organization's deals. A
        diagnostic read is allowed to be slow and complete; it is not allowed to be presented as
        identity, so `ensure_deal` does not use it.
        """
        name = _text(organization, "organization", "find_deals_for_organization")
        deals: list[CrmDeal] = []
        for page in range(max_pages):
            rows = self.find_documents(
                CRM_DEAL,
                [["organization", "=", name]],
                fields=list(DEAL_FIELDS),
                limit=DIAGNOSTIC_PAGE_SIZE,
                limit_start=page * DIAGNOSTIC_PAGE_SIZE,
                order_by="modified desc",
            )
            deals.extend(_deal(row) for row in rows)
            if len(rows) < DIAGNOSTIC_PAGE_SIZE:
                break
        return deals

    def ensure_deal(
        self,
        *,
        external_opportunity_id: str,
        organization: str,
        status: str,
        lead: str = "",
        deal_owner: str = "",
        expected_deal_value: str = "",
        expected_closure_date: str = "",
        currency: str = "",
    ) -> CrmDeal:
        """Create one Deal for this opportunity, or return the one that already carries it.

        The opportunity identifier is required and is the only identity used. Two opportunities for
        the same organization at the same status are two Deals, because they have two identifiers;
        the same identifier always resolves to the same Deal, however old it is.
        """
        identity = _text(
            external_opportunity_id, "external_opportunity_id", "ensure_deal"
        )
        org = _text(organization, "organization", "ensure_deal")
        state = _text(status, "status", "ensure_deal")
        if not self.deal_identity_supported():
            raise CrmCapabilityUnavailable(
                "ensure_deal",
                f"this Site has no {DEAL_IDENTITY_FIELD} field on {CRM_DEAL}, so a created Deal "
                "could not be found again; the create is refused rather than made unidentifiable",
            )
        payload = {
            "organization": org,
            "status": state,
            "lead": lead,
            "deal_owner": deal_owner,
            "expected_deal_value": expected_deal_value,
            "expected_closure_date": expected_closure_date,
            "currency": currency,
            DEAL_IDENTITY_FIELD: identity,
        }
        result = self._create_once(
            operation="ensure_deal",
            key=f"crm:deal:{identity}",
            identity_keyed=True,
            doctype=CRM_DEAL,
            payload=payload,
            find_existing=lambda: (
                existing.name if (existing := self.find_deal_by_opportunity(identity)) else None
            ),
            reconcile=lambda: self._find_by_operation_key(CRM_DEAL, f"crm:deal:{identity}"),
        )
        if not result.remote_ref:
            raise CrmRequestRefused("ensure_deal", "the Site did not return a name for the deal")
        return self.get_deal(result.remote_ref)

    # -- readiness -------------------------------------------------------
    def doctype_probes(self) -> tuple[DoctypeProbe, ...]:
        """Every CRM DocType with the reason it is or is not readable."""
        return tuple(self.probe_doctype(doctype) for doctype in CRM_REQUIRED_DOCTYPES)

    def missing_doctypes(self) -> tuple[str, ...]:
        """The CRM DocTypes this credential cannot read on this Site."""
        return tuple(probe.doctype for probe in self.doctype_probes() if not probe.available)

    # -- internals -------------------------------------------------------
    def _first_name(self, doctype: str, filters: Sequence[Sequence[Any]]) -> str | None:
        rows = self.find_documents(doctype, filters, fields=["name"], limit=1)
        if not rows:
            return None
        name = rows[0].get("name")
        return str(name) if name else None

    def _find_by_operation_key(self, doctype: str, key: str) -> str | None:
        if not self.supports_field(doctype, CRM_OPERATION_KEY_FIELD):
            return None
        rows = self.find_documents(
            doctype, [[CRM_OPERATION_KEY_FIELD, "=", key]], fields=["name"], limit=1
        )
        if not rows:
            return None
        name = rows[0].get("name")
        return str(name) if name else None


def _lead(document: Mapping[str, Any], *, created: bool) -> CrmLead:
    return CrmLead(
        name=str(document.get("name") or ""),
        email=str(document.get("email") or ""),
        status=str(document.get("status") or ""),
        organization=str(document.get("organization") or ""),
        converted=bool(document.get("converted") or 0),
        created=created,
    )


def _deal(document: Mapping[str, Any]) -> CrmDeal:
    return CrmDeal(
        name=str(document.get("name") or ""),
        organization=str(document.get("organization") or ""),
        status=str(document.get("status") or ""),
        deal_value=str(document.get("expected_deal_value") or ""),
        expected_closure_date=str(document.get("expected_closure_date") or ""),
        opportunity_id=str(document.get(DEAL_IDENTITY_FIELD) or ""),
        erpnext_customer=str(document.get(ERP_NEXT_CUSTOMER_FIELD) or ""),
        contacts=_deal_contacts(document),
    )


def _deal_contacts(document: Mapping[str, Any]) -> tuple[CrmDealContact, ...]:
    """The Deal's `CRM Contacts` child rows, or no contacts when the Deal carries none.

    A child row that is not an object is a malformed answer and is refused rather than read as an
    absent contact, and a Deal with no child table at all is an empty tuple.
    """
    raw: object = document.get("contacts")
    if not isinstance(raw, list):
        return ()
    contacts: list[CrmDealContact] = []
    for row in cast("list[object]", raw):
        if not isinstance(row, Mapping):
            raise MalformedResponse(
                "frappe_crm",
                "get_deal",
                f"deal {str(document.get('name') or '')!r} carries a contact row that is not an "
                "object",
            )
        entry = cast("Mapping[str, Any]", row)
        contacts.append(
            CrmDealContact(
                contact=str(entry.get("contact") or ""),
                is_primary=bool(entry.get("is_primary")),
                full_name=str(entry.get("full_name") or ""),
                email=str(entry.get("email") or ""),
            )
        )
    return tuple(contacts)


__all__ = [
    "CRM_DEAL",
    "CRM_DEAL_STATUS",
    "CRM_LEAD",
    "CRM_LEAD_STATUS",
    "CRM_OPERATION_KEY_FIELD",
    "CRM_ORGANIZATION",
    "CRM_READ_OPERATION",
    "CRM_REQUIRED_DOCTYPES",
    "CRM_SETTINGS",
    "CRM_WRITE_OPERATION",
    "CrmContact",
    "CrmDealContact",
    "CrmSettings",
    "CrmCapabilityUnavailable",
    "CrmDeal",
    "CrmLead",
    "CrmOrganization",
    "CrmRequestRefused",
    "DEAL_IDENTITY_FIELD",
    "ERP_NEXT_CUSTOMER_FIELD",
    "FrappeCrmClient",
    "LEAD_WRITABLE_FIELDS",
]
