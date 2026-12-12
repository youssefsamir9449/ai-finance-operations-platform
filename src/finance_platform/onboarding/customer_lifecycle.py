"""One Customer per CRM Organization, created once and linked on both sides.

Frappe CRM and the agency's ERPNext both know how to create a Customer, and that is the problem this
module exists to remove. Upstream's CRM creates one from a Deal on two paths: when a Deal reaches the
status named in `ERPNext CRM Settings.create_customer_on_status_change`, and again - whatever that
setting says - when a Sales Order or a Quotation is opened for a Deal that has no Customer yet. Two
creation authorities produce two Customers for one customer, and the second one is the one nobody
chose.

So the platform is the authority, and the Customer's identity is the CRM Organization, not a name:

* `Customer.platform_crm_organization` holds the CRM Organization's document name, and it is unique on
  the Agency Site. A display name is not an identity - two Organizations may share one - and the unique
  index is the control that makes a duplicate impossible rather than unlikely.
* `CRM Deal.erpnext_customer` names the Customer. Upstream's own `get_local_customer()` reads that
  field, so a Deal that carries it never reaches upstream's creation code again.
* `Customer.crm_deal` records the Deal the Customer came from, written only when the Site has the field
  and only when it is empty.

**One Customer per organization, not per Deal.** An Organization is the legal counterparty; its Deals
are opportunities. A second Deal for the same Organization reuses the same Customer, and the reverse
link keeps naming the Deal that created it.

**Everything is validated before anything is written.** The Deal's organization, the registry binding
and any Customer the Deal or the registry already names are all checked first, so a run that must fail
fails before it has changed a single record. Then the writes happen in one order - Customer, its links,
the Deal's link, the registry last - and each one is read back, so a binding never claims a link the
Site does not hold and a retry after a partial failure reconciles what exists instead of creating more.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Protocol

from finance_platform.domain.integration_mappings import (
    AgencyReferences,
    CustomerRecord,
    MappingError,
)
from finance_platform.integrations.erpnext.agency import (
    CUSTOMER_ORGANIZATION_FIELD,
    AgencyErpNext,
)
from finance_platform.integrations.frappe_crm.client import FrappeCrmClient


class CustomerLinkConflict(MappingError):
    """Two records disagree about which customer this is, so nothing is written."""


class CustomerLifecycleBlocked(MappingError):
    """The Agency Site is not configured for platform-managed customer creation, so nothing is written."""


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

        Repeating the call changes nothing: the Customer is found by its Organization identity, the
        Deal's link is already set, and the registry already records it.
        """
        identifier = _text(customer_id, "customer_id")
        organization_name = _text(organization, "organization")
        deal_name = _text(deal, "deal")
        requested_customer = _text(customer_name, "customer_name")

        # 0. The Site must be configured so the CRM cannot create a Customer of its own.
        self._require_settings()

        # 1. Validate every existing relationship before writing anything.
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
        named = self._named_customer(deal_document.erpnext_customer, existing.erpnext_customer)
        if named:
            self._verify_customer(named, organization_name, registry_confirmed=bool(existing.erpnext_customer))

        # 2. Resolve or create the Customer by the Organization identity.
        customer = self._resolve_customer(named, requested_customer, organization_name, deal_name)

        # 3. Customer-side links, verified before the Deal is touched.
        origin = self._record_origin(customer, deal_name, organization_name)

        # 4. The Deal's link to the Customer, verified.
        self._crm.link_customer(deal_name, customer)

        # 5. The registry last, so it never claims a link the Site does not hold.
        return self._remember(record, organization_name, origin, customer)

    # -- validation ------------------------------------------------------
    def _require_settings(self) -> None:
        """Refuse unless the CRM's own Customer creation is disabled and the apps share one Site."""
        settings = self._crm.erpnext_crm_settings()
        if not settings.supports_platform_customer_creation():
            raise CustomerLifecycleBlocked(settings.refusal())

    def _named_customer(self, deal_customer: str, recorded_customer: str) -> str:
        """The Customer the Deal or the registry already names, refusing two different answers."""
        named = {name for name in (deal_customer, recorded_customer) if name}
        if len(named) > 1:
            raise CustomerLinkConflict(
                f"the CRM Deal names ERPNext Customer {deal_customer!r} and the registry records "
                f"{recorded_customer!r}; refusing to choose between them"
            )
        return named.pop() if named else ""

    def _verify_customer(self, customer: str, organization: str, *, registry_confirmed: bool) -> None:
        """Prove an existing Customer belongs to this Organization, or refuse.

        Three proofs are accepted, in order: the Customer's own Organization field, the Organization of
        the Deal it records as its origin, and the registry binding the platform itself wrote. A
        matching display name is not one of them.
        """
        recorded = self._agency.customer_organization_link(customer)
        if recorded:
            if recorded != organization:
                raise CustomerLinkConflict(
                    f"customer {customer} belongs to CRM Organization {recorded!r}, not {organization!r}"
                )
            return
        if self._agency.customer_deal_link_supported():
            origin = self._agency.customer_deal_link(customer)
            if origin:
                origin_document = self._crm.get_deal(origin)
                if origin_document.organization != organization:
                    raise CustomerLinkConflict(
                        f"customer {customer} records Deal {origin!r} of CRM Organization "
                        f"{origin_document.organization!r}, not {organization!r}"
                    )
                return
        if registry_confirmed:
            return
        raise CustomerLinkConflict(
            f"customer {customer} has no {CUSTOMER_ORGANIZATION_FIELD} reference, no originating Deal "
            f"and no registry binding, so it cannot be shown to belong to CRM Organization "
            f"{organization!r}; reconcile it by hand rather than adopting it"
        )

    # -- resolution ------------------------------------------------------
    def _resolve_customer(self, named: str, requested: str, organization: str, deal: str) -> str:
        """The Customer for this Organization, or a refusal when the sources disagree.

        Both identity sources are read on every attempt - the Organization field and the Deal a
        Customer records as its origin, which is what a Customer created before the field existed still
        carries - and so is the reference the Deal or the registry already names. Every non-empty answer
        has to be the same Customer. Returning as soon as one lookup succeeds would let a second
        Customer that already claims this Deal go unnoticed, and preferring either source would detach
        the other silently, so neither is preferred: they must agree, or nothing is written.

        A lookup that fails is not an empty lookup: the read raises, and this never reads a failure as
        "no Customer here". When the Site has no `crm_deal` field at all the deal lookup cannot run,
        which is a capability fact rather than a failed read, and the Organization identity is then the
        only source.
        """
        by_organization = self._agency.find_customer_by_organization(organization)
        by_deal = self._agency.find_customer_by_deal(deal)
        found = {name for name in (by_organization, by_deal, named) if name}
        if len(found) > 1:
            raise CustomerLinkConflict(
                f"the identity sources disagree about the customer for CRM Organization "
                f"{organization!r} and deal {deal!r}: {CUSTOMER_ORGANIZATION_FIELD} names "
                f"{by_organization or 'no customer'}, the deal origin names {by_deal or 'no customer'} "
                f"and the records name {named or 'no customer'}; refusing to choose between them"
            )
        if found:
            candidate = found.pop()
            self._verify_customer(candidate, organization, registry_confirmed=bool(named))
            self._agency.link_customer_organization(candidate, organization)
            return candidate
        return self._agency.ensure_customer(requested, crm_organization=organization).name

    def _record_origin(self, customer: str, deal: str, organization: str) -> str:
        """The Deal the Customer records as its origin, writing it only when it records none.

        A Customer that already records this Deal is done. One that records another Deal is either a
        second Deal of the same Organization - which keeps the original origin, because that is what
        the field means - or a Deal of another Organization, which is a conflict. The recorded Deal's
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


__all__ = [
    "CustomerBindingStore",
    "CustomerLifecycle",
    "CustomerLifecycleBlocked",
    "CustomerLinkConflict",
]
