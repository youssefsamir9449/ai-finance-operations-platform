"""The agency's own ERPNext operations: quotations, projects, tasks, timesheets, invoices, payments.

This is the agency as a business, not a customer's books. It talks to the **agency's** Frappe Site
through the same shared client as CRM, because they are the same Site, and it holds the agency's
legal Company so a caller cannot silently post into the wrong one.

Everything here creates drafts. Nothing submits: an agency document becomes official through the
same approval path as any other financial document, and this module deliberately has no submit
method to bypass it. Field requirements come from the pinned DocTypes, and a value the platform
cannot know (a naming series, a price list, a debit account) is supplied by the caller and refused
when missing, never invented.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from finance_platform.integrations.base import PermanentError
from finance_platform.integrations.frappe.client import FrappeClient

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

CUSTOMER_TYPES = ("Company", "Individual")
PAYMENT_TYPES = ("Receive", "Pay", "Internal Transfer")


class AgencyRequestRefused(PermanentError):
    """The call was refused before any request: the input cannot be sent honestly."""

    def __init__(self, operation: str, message: str) -> None:
        super().__init__("agency_erpnext", operation, message)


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
    """Typed agency operations over one Frappe client bound to the agency's Company."""

    def __init__(self, client: FrappeClient, *, company: str) -> None:
        if not company or not company.strip():
            raise AgencyRequestRefused(
                "__init__",
                "the agency's legal Company is required: agency records must not be created "
                "without knowing which Company they belong to",
            )
        self._client = client
        self.company = company.strip()

    @property
    def client(self) -> FrappeClient:
        return self._client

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
        existing = self._client.find_documents(
            CUSTOMER, [["customer_name", "=", name]], fields=["name"], limit=1
        )
        if existing:
            return AgencyRecord(CUSTOMER, str(existing[0]["name"]), created=False)
        document = self._client.create_document(
            CUSTOMER,
            {
                "customer_name": name,
                "customer_type": customer_type,
                "customer_group": customer_group,
                "territory": territory,
            },
        )
        return AgencyRecord(CUSTOMER, str(document["name"]), created=True)

    def ensure_project(
        self, project_name: str, *, naming_series: str, company: str = ""
    ) -> AgencyRecord:
        """Return the agency project with this name, creating it once.

        `naming_series` is required by the DocType with no default, so it is the caller's to supply:
        the platform does not invent a naming series for someone else's books.
        """
        name = _text(project_name, "project_name", "ensure_project")
        series = _text(naming_series, "naming_series", "ensure_project")
        existing = self._client.find_documents(
            PROJECT, [["project_name", "=", name]], fields=["name"], limit=1
        )
        if existing:
            return AgencyRecord(PROJECT, str(existing[0]["name"]), created=False)
        document = self._client.create_document(
            PROJECT,
            {
                "project_name": name,
                "company": company or self.company,
                "naming_series": series,
            },
        )
        return AgencyRecord(PROJECT, str(document["name"]), created=True)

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
        """
        title = _text(subject, "subject", "ensure_task")
        if reference:
            existing = self._client.find_documents(
                TASK,
                [["subject", "=", title], ["description", "like", f"%{reference}%"]],
                fields=["name"],
                limit=1,
            )
            if existing:
                return AgencyRecord(TASK, str(existing[0]["name"]), created=False)
        description_text = description
        if reference:
            description_text = f"{description}\n\nreference: {reference}".strip()
        document = self._client.create_document(
            TASK,
            {
                "subject": title,
                "project": project,
                "description": description_text,
                "priority": priority,
            },
        )
        return AgencyRecord(TASK, str(document["name"]), created=True)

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
        transaction_date: str = "",
        company: str = "",
    ) -> AgencyRecord:
        """Create a draft Quotation. Submitting it is a separate, approved decision."""
        payload = {
            "naming_series": _text(naming_series, "naming_series", "create_quotation"),
            "quotation_to": "Customer",
            "party_name": _text(customer, "customer", "create_quotation"),
            "company": company or self.company,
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
        document = self._client.create_document(QUOTATION, payload)
        return AgencyRecord(QUOTATION, str(document["name"]), created=True)

    def create_timesheet(
        self,
        *,
        employee: str,
        time_logs: Sequence[Mapping[str, Any]],
        naming_series: str,
        company: str = "",
    ) -> AgencyRecord:
        """Create a draft Timesheet from explicit time logs."""
        payload = {
            "naming_series": _text(naming_series, "naming_series", "create_timesheet"),
            "employee": _text(employee, "employee", "create_timesheet"),
            "company": company or self.company,
            "time_logs": _rows(time_logs, "time_logs", "create_timesheet"),
        }
        document = self._client.create_document(TIMESHEET, payload)
        return AgencyRecord(TIMESHEET, str(document["name"]), created=True)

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
        posting_date: str = "",
        project: str = "",
        company: str = "",
    ) -> AgencyRecord:
        """Create a draft agency Sales Invoice. It is not submitted here."""
        payload = {
            "naming_series": _text(naming_series, "naming_series", "create_sales_invoice"),
            "customer": _text(customer, "customer", "create_sales_invoice"),
            "company": company or self.company,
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
        document = self._client.create_document(SALES_INVOICE, payload)
        return AgencyRecord(SALES_INVOICE, str(document["name"]), created=True)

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
        payload: dict[str, Any] = {
            "naming_series": _text(naming_series, "naming_series", "create_payment_entry"),
            "payment_type": payment_type,
            "company": company or self.company,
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
        document = self._client.create_document(PAYMENT_ENTRY, payload)
        return AgencyRecord(PAYMENT_ENTRY, str(document["name"]), created=True)

    # -- readiness -------------------------------------------------------
    def missing_doctypes(self) -> tuple[str, ...]:
        """The agency DocTypes this credential cannot read on this Site."""
        return tuple(
            doctype
            for doctype in AGENCY_REQUIRED_DOCTYPES
            if not self._client.doctype_available(doctype)
        )


__all__ = [
    "AGENCY_REQUIRED_DOCTYPES",
    "AgencyErpNext",
    "AgencyRecord",
    "AgencyRequestRefused",
    "CUSTOMER",
    "PAYMENT_ENTRY",
    "PROJECT",
    "QUOTATION",
    "SALES_INVOICE",
    "TASK",
    "TIMESHEET",
]
