"""One Customer per CRM Organization, created once and linked on both sides.

Frappe CRM and the agency's ERPNext both know how to create a Customer, and that is the problem this
module exists to remove. Upstream's CRM creates one from a Deal on two paths: when a Deal reaches the
status named in `ERPNext CRM Settings.create_customer_on_status_change`, and again - whatever that
setting says - when a Sales Order or a Quotation is opened for a Deal that has no Customer yet. Two
creation authorities produce two Customers for one customer, and the second one is the one nobody
chose.

So the platform is the authority. `AgencyErpNext.ensure_customer` creates the Customer once, keyed by
its business name through the durable idempotency writer, and this module links it before any
commercial document exists:

* `CRM Deal.erpnext_customer` names the Customer. Upstream's own `get_local_customer()` reads that
  field, and a Deal that carries it never reaches upstream's creation code again.
* `Customer.crm_deal` records the Deal the Customer came from, written only when the Site has the
  field and only when it is empty.

**One Customer per organization, not per Deal.** A CRM Organization is the legal counterparty; its
Deals are opportunities. A second Deal for the same organization reuses the same Customer, and the
reverse link keeps naming the Deal that created it. A different organization is never treated as the
same customer because its display name matches: the Deal's own organization is read from the CRM and
compared, and a mismatch is refused rather than merged.

Nothing here is written optimistically. Each step reads what is there, refuses a conflict, writes one
value, and reads it back; the registry is updated last, so a failed or ambiguous write never leaves a
binding that claims a link the Site does not hold.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Protocol

from finance_platform.domain.integration_mappings import (
    AgencyReferences,
    CustomerRecord,
    MappingError,
)
from finance_platform.integrations.erpnext.agency import AgencyErpNext
from finance_platform.integrations.frappe_crm.client import FrappeCrmClient


class CustomerLinkConflict(MappingError):
    """Two records disagree about which customer this is, so nothing is written."""


class CustomerBindingStore(Protocol):
    """The part of the customer registry this lifecycle needs: read a binding, store it whole."""

    def get(self, customer_id: str) -> CustomerRecord: ...

    def add(self, record: CustomerRecord) -> CustomerRecord: ...


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CustomerLinkConflict(f"{label} is required and must be non-empty text")
    return value.strip()


class CustomerLifecycle:
    """Create and link one agency ERPNext Customer for a CRM-originated customer."""

    def __init__(
        self,
        *,
        agency: AgencyErpNext,
        crm: FrappeCrmClient,
        registry: CustomerBindingStore,
    ) -> None:
        self._agency = agency
        self._crm = crm
        self._registry = registry

    def ensure_linked_customer(
        self,
        *,
        customer_id: str,
        organization: str,
        deal: str,
        customer_name: str,
    ) -> CustomerRecord:
        """Return the customer's binding with its CRM and ERPNext links in place, creating once.

        Repeating the call changes nothing: the Customer is found by name, the Deal's link is already
        set, and the registry already records it. A conflict anywhere - a Deal in another
        organization, a Customer linked to another Deal, a binding that names another Customer - is
        refused before the next write rather than resolved by overwriting.
        """
        identifier = _text(customer_id, "customer_id")
        organization_name = _text(organization, "organization")
        deal_name = _text(deal, "deal")
        requested_customer = _text(customer_name, "customer_name")

        record = self._registry.get(identifier)
        existing = record.agency
        if existing.crm_organization and existing.crm_organization != organization_name:
            raise CustomerLinkConflict(
                f"customer {identifier} belongs to CRM Organization {existing.crm_organization!r}, "
                f"not {organization_name!r}"
            )

        deal_document = self._crm.get_deal(deal_name)
        if deal_document.organization != organization_name:
            raise CustomerLinkConflict(
                f"deal {deal_name} belongs to CRM Organization {deal_document.organization!r}, "
                f"not {organization_name!r}"
            )

        customer = self._customer_for(deal_document.erpnext_customer, requested_customer)
        if existing.erpnext_customer and existing.erpnext_customer != customer:
            raise CustomerLinkConflict(
                f"customer {identifier} is already linked to ERPNext Customer "
                f"{existing.erpnext_customer!r}, not {customer!r}"
            )
        self._crm.link_customer(deal_name, customer)
        origin = self._record_origin(customer, deal_name, organization_name)
        return self._remember(record, organization_name, origin, customer)

    # -- steps -----------------------------------------------------------
    def _customer_for(self, linked: str, requested: str) -> str:
        """The Customer this Deal belongs to: the one it already names, or the one we create.

        A Deal that already names a Customer keeps it. The name a caller passes is the Customer's
        business name, which is what the Customer is created from; it is not the document name, so it
        is not compared with one.
        """
        if linked:
            return linked
        return self._agency.ensure_customer(requested).name

    def _record_origin(self, customer: str, deal: str, organization: str) -> str:
        """The Deal the Customer records as its origin, writing it only when it records none.

        A Customer that already records this Deal is done. One that records another Deal is either a
        second Deal of the same organization - which keeps the original origin, because that is what
        the field means - or a Deal of another organization, which is a conflict. The recorded Deal's
        organization is read from the CRM to tell those two apart; the answer is never assumed.
        """
        if not self._agency.customer_deal_link_supported():
            return deal
        recorded = self._agency.customer_deal_link(customer)
        if not recorded:
            self._agency.link_customer_to_deal(customer, deal)
            return deal
        if recorded == deal:
            return recorded
        origin = self._crm.get_deal(recorded)
        if origin.organization != organization:
            raise CustomerLinkConflict(
                f"customer {customer} records Deal {recorded!r} of CRM Organization "
                f"{origin.organization!r}, not {organization!r}"
            )
        return recorded

    def _remember(
        self, record: CustomerRecord, organization: str, origin: str, customer: str
    ) -> CustomerRecord:
        """Store the references last, so a binding never claims a link the Site does not hold."""
        updated = replace(
            record,
            agency=AgencyReferences(
                crm_organization=organization,
                crm_contact=record.agency.crm_contact,
                crm_deal=origin,
                erpnext_customer=customer,
                agency_project=record.agency.agency_project,
            ),
        )
        if updated == record:
            return record
        return self._registry.add(updated)


__all__ = ["CustomerBindingStore", "CustomerLifecycle", "CustomerLinkConflict"]
