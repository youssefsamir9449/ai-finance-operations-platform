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

import threading
from contextlib import contextmanager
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
from finance_platform.integrations.frappe.client import FrappeClient, _normalise_url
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


#: DocTypes whose records belong to one Company on the agency Site. A write to one of these through
#: the agency transport must name the agency's own Company, whoever the caller is.
AGENCY_COMPANY_SCOPED_DOCTYPES: frozenset[str] = frozenset(
    {QUOTATION, PROJECT, TIMESHEET, SALES_INVOICE, PAYMENT_ENTRY}
)


class AgencySiteTransport(FrappeClient):
    """The agency Site's transport: drafts and reads only, on the agency's own DocTypes.

    Three things are structural here rather than left to the typed adapter above it:

    * `SUBMIT_OPERATION = None`, so submission raises `UnsupportedOperation` from the transport
      itself instead of depending on a permission that a different credential could grant;
    * `ALLOWED_DOCTYPES`, so a generic call cannot reach any DocType the agency operations do not
      use;
    * the Company check, so a generic create or update of a Company-scoped record cannot name another
      Company even if it never passes through `AgencyErpNext`.
    """

    service = "agency_frappe"
    READ_OPERATION = AGENCY_READ_OPERATION
    WRITE_OPERATION = AGENCY_WRITE_OPERATION
    GL_READ_OPERATION = AGENCY_READ_OPERATION
    SUBMIT_OPERATION = None
    ALLOWED_DOCTYPES = AGENCY_REQUIRED_DOCTYPES
    COMPANY_SCOPED_DOCTYPES = AGENCY_COMPANY_SCOPED_DOCTYPES

    def __init__(self, *args: Any, **kw: Any) -> None:
        #: How deep *this thread* is inside one of the transport's own validated methods. `request()`
        #: refuses a call that is not inside one, so those methods are the only way to send anything.
        #: It is thread-local on purpose: a shared counter would let one thread's typed read open the
        #: raw path for another thread's direct call.
        self._scope = threading.local()
        super().__init__(*args, **kw)

    @contextmanager
    def _scoped_call(self, operation: str):  # type: ignore[no-untyped-def]
        """Mark a call as coming from a method that has already enforced DocType and Company."""
        depth = getattr(self._scope, "depth", 0)
        self._scope.depth = depth + 1
        try:
            yield
        finally:
            self._scope.depth = depth

    @property
    def company(self) -> str:
        """The Company this transport may write for, from the authority it was composed with."""
        return str(getattr(self._authorizer, "company", "") or "")

    def ensure_authorizer(self, authorizer, *, allow_same_authority: bool = True) -> None:  # type: ignore[no-untyped-def]
        """Only an agency boundary may drive the agency Site's transport.

        `DenyAllAuthorizer` is allowed because it is the unbound state: it authorizes nothing, so
        binding it cannot widen what this transport may do.
        """
        if not isinstance(authorizer, (AgencyAuthorizer, DenyAllAuthorizer)):
            raise AgencyRequestRefused(
                "bind authorizer",
                "this transport belongs to the agency Site; a non-agency authorization boundary "
                "cannot be bound to it",
            )
        super().ensure_authorizer(authorizer, allow_same_authority=allow_same_authority)

    def _check_doctype(self, doctype: str, operation: str) -> None:
        if doctype not in self.ALLOWED_DOCTYPES:
            raise AgencyRequestRefused(
                operation,
                f"{doctype!r} is not one of the agency DocTypes this transport may touch",
            )

    def _check_company(self, doctype: str, document: Mapping[str, Any], operation: str) -> None:
        if doctype not in self.COMPANY_SCOPED_DOCTYPES:
            return
        company = self.company
        if not company:
            raise AgencyRequestRefused(
                operation,
                "this transport has no agency Company bound to it, so a Company-scoped record "
                "cannot be written",
            )
        supplied = str(document.get("company") or "").strip()
        if supplied != company:
            raise AgencyRequestRefused(
                operation,
                f"a {doctype} written through the agency transport must belong to the agency's "
                f"Company {company!r}, not {supplied or 'no Company'!r}",
            )

    # -- the raw HTTP path ------------------------------------------------
    def _permitted_path(self, path: str) -> bool:
        """Whether a raw path is one of the agency transport's own routes.

        This is the lowest gate: whatever a caller does - a typed method, an inherited generic one,
        or `request()` directly - the only URLs this transport will send are its own DocType routes
        and the v2 count route. A path for another DocType, an arbitrary `/api/method/...` RPC or the
        v1 submit RPC is refused here, before any request is built.
        """
        cleaned = unquote(path or "").strip()
        segments = [segment for segment in cleaned.split("/") if segment]
        if len(segments) >= 3 and segments[0] == "api" and segments[1] == "resource":
            return segments[2] in self.ALLOWED_DOCTYPES and len(segments) <= 4
        if (
            len(segments) == 5
            and segments[0] == "api"
            and segments[1] == "v2"
            and segments[2] == "doctype"
            and segments[4] == "count"
        ):
            return segments[3] in self.ALLOWED_DOCTYPES
        return False

    def request(self, method, path, **kw):  # type: ignore[no-untyped-def]
        """The lowest gate, and a closed one.

        A path outside the agency DocTypes is refused, and so is any call that is not being made by
        one of this transport's own methods. Those methods are where the DocType, the Company and the
        read scoping are enforced; a raw `request()` would skip all three, so there is no raw path at
        all. This is deliberately narrower than "allowed routes": an allowed route reached directly
        would still be an unfiltered list or a write to another Company.
        """
        if not self._permitted_path(path):
            raise AgencyRequestRefused(
                f"{method} {path}",
                "this transport only reaches the agency DocTypes it is composed for",
            )
        if getattr(self._scope, "depth", 0) == 0:
            raise AgencyRequestRefused(
                f"{method} {path}",
                "the agency transport has no raw request path: reads and writes go through its own "
                "methods, which enforce the DocType, the Company and the read scoping",
            )
        return super().request(method, path, **kw)

    # -- reads ------------------------------------------------------------
    def get_document(self, doctype: str, name: str) -> dict[str, Any]:
        self._check_doctype(doctype, f"get {doctype}")
        with self._scoped_call(f"get {doctype}"):
            document = super().get_document(doctype, name)
        self._check_record_company(doctype, document, f"get {doctype}")
        return document

    def find_documents(self, doctype, filters, *, fields=None, **kw):  # type: ignore[no-untyped-def]
        self._check_doctype(doctype, f"list {doctype}")
        scoped_filters = list(filters or [])
        requested_fields = list(fields) if fields else None
        if doctype in self.COMPANY_SCOPED_DOCTYPES:
            scoped_filters = self._scoped_filters(scoped_filters, f"list {doctype}")
            if requested_fields is not None and "company" not in requested_fields:
                # The field is fetched so the answer can be attributed, and removed again below, so
                # a caller that did not ask for it does not receive it.
                requested_fields = [*requested_fields, "company"]
        with self._scoped_call(f"list {doctype}"):
            rows = super().find_documents(
                doctype, scoped_filters, fields=requested_fields, **kw
            )
        if doctype in self.COMPANY_SCOPED_DOCTYPES:
            for row in rows:
                self._check_record_company(doctype, row, f"list {doctype}")
            if fields is not None and "company" not in fields:
                rows = [{k: v for k, v in row.items() if k != "company"} for row in rows]
        return rows

    def count_documents(self, doctype: str, filters) -> int:  # type: ignore[no-untyped-def]
        self._check_doctype(doctype, f"count {doctype}")
        scoped = list(filters or [])
        if doctype in self.COMPANY_SCOPED_DOCTYPES:
            scoped = self._scoped_filters(scoped, f"count {doctype}")
        with self._scoped_call(f"count {doctype}"):
            return super().count_documents(doctype, scoped)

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
        for condition in filters:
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
        if any(str(condition[0]) == "company" for condition in filters):
            return filters
        return [*filters, ["company", "=", company]]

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



    def create_document(self, doctype: str, document) -> dict[str, Any]:  # type: ignore[no-untyped-def]
        self._check_doctype(doctype, f"create {doctype}")
        self._check_company(doctype, document, f"create {doctype}")
        with self._scoped_call(f"create {doctype}"):
            return super().create_document(doctype, document)

    def update_document(self, doctype: str, name: str, document) -> dict[str, Any]:  # type: ignore[no-untyped-def]
        self._check_doctype(doctype, f"update {doctype}")
        self._check_company(doctype, document, f"update {doctype}")
        with self._scoped_call(f"update {doctype}"):
            return super().update_document(doctype, name, document)

    def doctype_available(self, doctype: str) -> bool:
        """The readiness probe, on the agency DocTypes only.

        It is a metadata probe: one name column, nothing written, and no row returned to a caller. It
        is wrapped in the same scope as the typed reads so that it is the only other way to send.
        """
        self._check_doctype(doctype, f"probe {doctype}")
        with self._scoped_call(f"probe {doctype}"):
            return super().doctype_available(doctype)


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
