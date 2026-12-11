"""Frappe CRM: the agency's sales CRM, over the Frappe REST API.

CRM is an app on the agency's own Frappe Site, not on a customer Site, so every operation here is an
agency-internal one: it never carries a customer scope, and holding it grants nothing on any
customer's ERPNext.

The operations are typed and purpose-specific on purpose. There is no generic "write any DocType"
call: a caller can create or update a lead, ensure an organization, and read a deal, and nothing
else. Field names and their required-ness are taken from the pinned DocTypes (see
docs/integrations/frappe-crm.md), and a status is never invented: the caller supplies one, because
`status` is a Link to a table the Site defines.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from finance_platform.integrations.base import PermanentError
from finance_platform.integrations.frappe.client import FrappeClient

#: The DocTypes this adapter needs. A Site missing one is not ready for CRM operations.
CRM_LEAD = "CRM Lead"
CRM_DEAL = "CRM Deal"
CRM_ORGANIZATION = "CRM Organization"
CRM_CONTACT = "Contact"
CRM_LEAD_STATUS = "CRM Lead Status"
CRM_DEAL_STATUS = "CRM Deal Status"

CRM_REQUIRED_DOCTYPES: tuple[str, ...] = (
    CRM_ORGANIZATION,
    CRM_LEAD,
    CRM_DEAL,
    CRM_CONTACT,
    CRM_LEAD_STATUS,
    CRM_DEAL_STATUS,
)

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
)


class CrmRequestRefused(PermanentError):
    """The call was refused before any request: the input cannot be sent honestly."""

    def __init__(self, operation: str, message: str) -> None:
        super().__init__("frappe_crm", operation, message)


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
class CrmDeal:
    name: str
    organization: str
    status: str
    deal_value: str
    expected_closure_date: str


def _text(value: object, label: str, operation: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CrmRequestRefused(operation, f"{label} is required and must be non-empty text")
    return value.strip()


class FrappeCrmClient(FrappeClient):
    service = "frappe_crm"

    # -- organizations ---------------------------------------------------
    def ensure_organization(self, organization_name: str) -> CrmOrganization:
        """Return the organization, creating it once. `CRM Organization` is autonamed by its name."""
        name = _text(organization_name, "organization_name", "ensure_organization")
        existing = self.find_documents(
            CRM_ORGANIZATION, [["organization_name", "=", name]], fields=["name"], limit=1
        )
        if existing:
            return CrmOrganization(name=str(existing[0]["name"]), created=False)
        document = self.create_document(
            CRM_ORGANIZATION, {"organization_name": name}
        )
        return CrmOrganization(name=str(document["name"]), created=True)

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

        The email address is the platform's identity for a lead, so the pre-read is what makes the
        call idempotent. The CRM does not enforce uniqueness on `email`, so a concurrent create can
        still produce a second lead; that is documented in the integration contract rather than
        papered over with a retry that would hide it.
        """
        address = _text(email, "email", "ensure_lead")
        if "@" not in address:
            raise CrmRequestRefused("ensure_lead", f"{address!r} is not an email address")
        first = _text(first_name, "first_name", "ensure_lead")
        state = _text(status, "status", "ensure_lead")

        existing = self.find_lead_by_email(address)
        if existing is not None:
            return CrmLead(
                name=existing.name,
                email=existing.email,
                status=existing.status,
                organization=existing.organization,
                converted=existing.converted,
                created=False,
            )

        document = self.create_document(
            CRM_LEAD,
            {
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
            },
        )
        return _lead(document, created=True)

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

    def find_deals_for_organization(self, organization: str) -> list[CrmDeal]:
        name = _text(organization, "organization", "find_deals_for_organization")
        rows = self.find_documents(
            CRM_DEAL,
            [["organization", "=", name]],
            fields=list(DEAL_FIELDS),
            limit=50,
            order_by="modified desc",
        )
        return [_deal(row) for row in rows]

    def ensure_deal(
        self,
        *,
        organization: str,
        status: str,
        lead: str = "",
        deal_owner: str = "",
        expected_deal_value: str = "",
        expected_closure_date: str = "",
        currency: str = "",
    ) -> CrmDeal:
        """Create one open deal for the organization, or return the one that already exists."""
        org = _text(organization, "organization", "ensure_deal")
        state = _text(status, "status", "ensure_deal")
        for existing in self.find_deals_for_organization(org):
            if existing.status == state:
                return existing
        document = self.create_document(
            CRM_DEAL,
            {
                "organization": org,
                "status": state,
                "lead": lead,
                "deal_owner": deal_owner,
                "expected_deal_value": expected_deal_value,
                "expected_closure_date": expected_closure_date,
                "currency": currency,
            },
        )
        return _deal(document)

    # -- readiness -------------------------------------------------------
    def missing_doctypes(self) -> tuple[str, ...]:
        """The CRM DocTypes this credential cannot read on this Site."""
        return tuple(
            doctype
            for doctype in CRM_REQUIRED_DOCTYPES
            if not self.doctype_available(doctype)
        )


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
    )


__all__ = [
    "CRM_DEAL",
    "CRM_DEAL_STATUS",
    "CRM_LEAD",
    "CRM_LEAD_STATUS",
    "CRM_ORGANIZATION",
    "CRM_REQUIRED_DOCTYPES",
    "CrmDeal",
    "CrmLead",
    "CrmOrganization",
    "CrmRequestRefused",
    "FrappeCrmClient",
    "LEAD_WRITABLE_FIELDS",
]
