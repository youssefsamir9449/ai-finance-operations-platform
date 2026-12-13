"""One legal CRM identity to one ERPNext Customer, created once and linked on both sides.

Frappe CRM and the agency's ERPNext both know how to create a Customer, and that is the problem this
module exists to remove. Upstream's CRM creates one from a Deal on three paths: when a Deal reaches
the status named in `ERPNext CRM Settings.create_customer_on_status_change`, and - whatever that
checkbox says - when a Sales Order is saved or a Sales Order form is opened for a Deal-linked
Quotation that has no Customer yet. Two creation authorities produce two Customers for one customer,
and the second one is the one nobody chose.

The supported control is two-sided, and both sides are verified before anything is written:

* The CRM app's own settings must be in the supported shape (`enabled`, no status-change hook, same
  Site). That disables the first path. It does **not** disable the Sales Order and Quotation paths,
  which consult `enabled` alone.
* ERPNext's own `CRM Settings.enable_frappe_crm_data_synchronization` must stay clear. Every native
  path funnels into `erpnext.crm.frappe_crm_api.create_customer`, whose first statement throws while
  that gate is closed - read at the pinned revisions `crm@b625726a`, `erpnext@316a03a`. The gate is
  also why an unmapped Deal fails closed there instead of quietly getting a Customer: a Sales Order
  for a Deal the platform never provisioned is refused by the Site until the Customer is chosen.

What the gate does not close is the reuse lookup: upstream's `get_local_customer` reads
`Customer.crm_deal` and then `CRM Deal.erpnext_customer`, both of which the platform writes, so
native processing of a platform-provisioned Deal resolves the platform's Customer and never reaches
the blocked create. Reuse is what the linked Deal gets; prevention is what the unlinked Deal needs.

The Customer's legal identity is a CRM record, never a display value:

* A Deal with an Organization is a Company Customer identified by the CRM Organization's document
  name, held in `Customer.platform_crm_organization`, unique on the Agency Site. Two Organizations
  may share a display name; the unique index is the control that makes a duplicate impossible.
* A Deal without an Organization is an Individual Customer identified by the framework `Contact`
  record its single `is_primary` child-table row names, held in `Customer.platform_crm_contact`,
  unique on the Site. A person's name or email is not an identity: a Deal with no primary contact,
  or two of them, has no legal identity and is refused.

**One Customer per legal identity, not per Deal.** An Organization's Deals are opportunities; a
person's Deals are engagements. A second Deal for the same identity reuses the same Customer, and
the reverse link keeps naming the Deal that created it.

**Everything is validated before anything is written.** The Deal's identity, the registry binding,
any Customer the Deal or the registry already names, the Customer's own record (type and identity
fields), its originating Deal, and that Deal's back-reference are all checked first, so a run that
must fail fails before it has changed a single record. The Site must also prove, before any write,
that it can record and atomically claim an origin: a Customer whose `crm_deal` field or claim
endpoint is missing cannot be provisioned, because there is no fallback that assumes the current
Deal already is the persisted origin. Then the writes happen in one order -
Customer, its links, the Deal's link, the registry last - and each one is read back, so a binding
never claims a link the Site does not hold and a retry after a partial failure reconciles what
exists instead of creating more. A missing reciprocal reference is repaired only after the identity
and the relationship it completes have been independently verified; a conflicting one is refused
rather than overwritten.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Protocol

from finance_platform.domain.integration_mappings import (
    AgencyReferences,
    CustomerRecord,
    MappingError,
)
from finance_platform.integrations.erpnext.agency import (
    CUSTOMER_CONTACT_FIELD,
    CUSTOMER_ORGANIZATION_FIELD,
    AgencyErpNext,
)
from finance_platform.integrations.frappe_crm.client import (
    CrmDeal,
    FrappeCrmClient,
)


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


#: The Customer type a Deal's identity requires, read from the Deal itself the way upstream's
#: `create_customer_from_deal` splits the two cases at the pinned revision.
COMPANY_CUSTOMER_TYPE = "Company"
INDIVIDUAL_CUSTOMER_TYPE = "Individual"


@dataclass(frozen=True)
class _LegalIdentity:
    """The one legal party a Deal belongs to, as a CRM record rather than a display value."""

    kind: str
    organization: str = ""
    contact: str = ""
    display: str = ""

    @property
    def value(self) -> str:
        return self.organization or self.contact

    @property
    def customer_type(self) -> str:
        return COMPANY_CUSTOMER_TYPE if self.kind == "company" else INDIVIDUAL_CUSTOMER_TYPE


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
        deal: str,
        customer_name: str = "",
        organization: str = "",
    ) -> CustomerRecord:
        """Return the customer's binding with its CRM and ERPNext links in place, creating once.

        The Deal decides the legal identity. A Deal with an Organization is a Company Customer:
        pass that Organization in `organization` and its display name in `customer_name`. A Deal
        without one is an Individual Customer identified by the Contact its single primary row
        names: pass neither, because the Customer's display name is read from the Contact record
        and a caller-supplied name is not an identity. Repeating the call changes nothing: the
        Customer is found by its identity, the Deal's link is already set, and the registry already
        records it.
        """
        identifier = _text(customer_id, "customer_id")
        deal_name = _text(deal, "deal")
        organization_name = (organization or "").strip()
        requested_customer = (customer_name or "").strip()

        # 0. The Site must be configured so no native CRM path can create a Customer of its own,
        #    and must be able to record and atomically claim the origin this run establishes.
        self._require_settings()
        self._require_origin_capability()

        # 1. The Deal decides the legal identity, and every existing relationship is validated
        #    before anything is written.
        record = self._registry.get(identifier)
        deal_document = self._crm.get_deal(deal_name)
        identity = self._legal_identity(deal_document, organization_name, requested_customer)
        self._require_registry_agreement(record, identity)
        named = self._named_customer(deal_document.erpnext_customer, record.agency.erpnext_customer)
        if named:
            self._verify_customer(named, identity, registry_confirmed=bool(record.agency.erpnext_customer))

        # 2. Resolve or create the Customer by the legal identity, verifying what is adopted.
        customer = self._resolve_customer(named, identity, deal_name)

        # 3. Customer-side links, verified before the Deal is touched. The origin is claimed
        #    atomically first, so a request that loses it to a Deal of another legal party has
        #    written nothing yet; only then is a legacy Customer's identity field completed.
        origin = self._record_origin(customer, deal_name, identity)
        self._complete_identity(customer, identity)

        # 4. The Deal's link to the Customer, verified.
        self._crm.link_customer(deal_name, customer)

        # 5. The registry last, so it never claims a link the Site does not hold.
        return self._remember(record, identity, origin, customer)

    # -- validation ------------------------------------------------------
    def _require_settings(self) -> None:
        """Refuse unless both creation gates hold: the CRM app's shape and ERPNext's own sync gate.

        The CRM settings are the CRM-app half: the status-change hook must be off and the apps must
        share one Site. The ERPNext-side gate is the half that actually closes the Sales Order and
        Quotation paths, because they do not consult `create_customer_on_status_change` at all: the
        create they funnel into throws while `enable_frappe_crm_data_synchronization` is clear. A
        Site in any other shape cannot onboard a customer.
        """
        settings = self._crm.erpnext_crm_settings()
        if not settings.supports_platform_customer_creation():
            raise CustomerLifecycleBlocked(settings.refusal())
        if not self._agency.native_crm_customer_creation_blocked():
            raise CustomerLifecycleBlocked(
                "ERPNext's own CRM Settings has enable_frappe_crm_data_synchronization enabled, so "
                "the CRM's Sales Order and Quotation paths can create an ERPNext Customer of their "
                "own; clear that setting so the platform is the only creation authority"
            )

    def _require_origin_capability(self) -> None:
        """Refuse before any write unless the Site can record and atomically claim an origin.

        The originating Deal is established through the Site-side claim and nowhere else, so a
        Site whose Customer carries no `crm_deal` field cannot onboard a customer at all:
        proceeding would create a Customer the platform could never prove came from this Deal,
        and assuming the current Deal already is the persisted origin is exactly the fallback
        this refusal exists to make impossible. A capability probe that could not be taken
        fails on its own and is never read as "the field is absent".
        """
        if not self._agency.customer_deal_link_supported():
            raise CustomerLifecycleBlocked(
                "this Site's Customer has no crm_deal field, so the originating Deal can be "
                "neither recorded nor atomically claimed; the platform does not assume the "
                "current Deal is the persisted origin, so no customer is provisioned - install "
                "the CRM link fields and the staging extension the deployment documents require"
            )

    def _legal_identity(
        self, deal_document: CrmDeal, organization: str, customer_name: str
    ) -> _LegalIdentity:
        """The one legal party the Deal belongs to, read from the Deal and verified.

        A Deal that names an Organization is a Company customer of that Organization - the caller
        must name the same Organization and its display name. A Deal without one is an Individual
        customer of the Contact its single `is_primary` row names - the caller supplies neither an
        Organization nor a display name, because both the identity and the honest display name come
        from the Contact record. Anything else is an ambiguous or missing legal identity, and it is
        refused rather than guessed: a person's name or email is a display value, not an identity.
        """
        if deal_document.organization:
            if not organization:
                raise CustomerLinkConflict(
                    f"deal {deal_document.name} belongs to CRM Organization "
                    f"{deal_document.organization!r}, so it is a Company customer; name that "
                    "Organization rather than onboarding the Deal without a legal identity"
                )
            if deal_document.organization != organization:
                raise CustomerLinkConflict(
                    f"deal {deal_document.name} belongs to CRM Organization "
                    f"{deal_document.organization!r}, not {organization!r}"
                )
            if not customer_name:
                raise CustomerLinkConflict(
                    "a Company Customer requires the display name it is created under; the "
                    "Organization's document name is its identity, not its display name"
                )
            return _LegalIdentity(
                kind="company", organization=organization, display=customer_name
            )
        if organization or customer_name:
            raise CustomerLinkConflict(
                f"deal {deal_document.name} has no CRM Organization, so its legal identity is the "
                "Contact its single primary row names, not a caller-supplied Organization or "
                "display name"
            )
        primaries = [row for row in deal_document.contacts if row.is_primary and row.contact]
        if not primaries:
            raise CustomerLinkConflict(
                f"deal {deal_document.name} has no primary Contact, so it names no individual "
                "legal identity; the Customer would be unidentifiable and is not created"
            )
        if len(primaries) > 1:
            raise CustomerLinkConflict(
                f"deal {deal_document.name} has {len(primaries)} primary Contacts, so its individual "
                "legal identity is ambiguous; the Customer is not created"
            )
        contact = self._crm.get_contact(primaries[0].contact)
        display = f"{contact.first_name} {contact.last_name}".strip() or contact.name
        return _LegalIdentity(kind="individual", contact=contact.name, display=display)

    def _require_registry_agreement(self, record: CustomerRecord, identity: _LegalIdentity) -> None:
        """The registry binding must not name a different legal party or a different kind."""
        existing = record.agency
        if identity.kind == "company":
            if existing.crm_contact:
                raise CustomerLinkConflict(
                    f"customer {record.customer_id} is recorded as an Individual of CRM Contact "
                    f"{existing.crm_contact!r}, so it is not the Company this Deal belongs to"
                )
            if existing.crm_organization and existing.crm_organization != identity.organization:
                raise CustomerLinkConflict(
                    f"customer {record.customer_id} belongs to CRM Organization "
                    f"{existing.crm_organization!r}, not {identity.organization!r}"
                )
        else:
            if existing.crm_organization:
                raise CustomerLinkConflict(
                    f"customer {record.customer_id} is recorded as a Company of CRM Organization "
                    f"{existing.crm_organization!r}, so it is not the Individual this Deal belongs to"
                )
            if existing.crm_contact and existing.crm_contact != identity.contact:
                raise CustomerLinkConflict(
                    f"customer {record.customer_id} belongs to CRM Contact "
                    f"{existing.crm_contact!r}, not {identity.contact!r}"
                )

    def _named_customer(self, deal_customer: str, recorded_customer: str) -> str:
        """The Customer the Deal or the registry already names, refusing two different answers."""
        named = {name for name in (deal_customer, recorded_customer) if name}
        if len(named) > 1:
            raise CustomerLinkConflict(
                f"the CRM Deal names ERPNext Customer {deal_customer!r} and the registry records "
                f"{recorded_customer!r}; refusing to choose between them"
            )
        return named.pop() if named else ""

    def _verify_customer(
        self, customer: str, identity: _LegalIdentity, *, registry_confirmed: bool
    ) -> None:
        """Prove an existing Customer is this legal party, or refuse.

        The Customer's own record is read first, so a reference to a Customer that does not exist
        fails as a missing record instead of being read as a link. Its Customer type must match the
        identity's kind. A Customer is then exactly one kind of legal party, which is checked
        before anything else about the identity is trusted: the identity field of the other kind
        must be empty, so a record carrying both a CRM Organization and a CRM Contact - or the
        wrong one for its type - is refused rather than repaired by erasing a field. The matching
        identity field, when the record carries one, must hold exactly the identity that was
        asked for; the alternatives for a record without it are the Deal it records as its origin,
        when that Deal belongs to the same legal party, and the registry binding the platform
        itself wrote. A matching display name is not one of the proofs, and neither is a bare
        non-empty `crm_deal` string: the originating Deal is read from the CRM, it must belong to
        the same legal party, and its own `erpnext_customer` back-reference must either be missing
        (repairable, once everything else is verified) or name this same Customer.
        """
        view = self._agency.read_customer_identity(customer)
        if view.customer_type != identity.customer_type:
            raise CustomerLinkConflict(
                f"customer {customer} is a {view.customer_type or 'blank'} Customer, not the "
                f"{identity.customer_type} this legal identity requires"
            )
        opposite = view.crm_contact if identity.kind == "company" else view.crm_organization
        if opposite:
            raise CustomerLinkConflict(
                f"customer {customer} carries "
                f"{CUSTOMER_CONTACT_FIELD if identity.kind == 'company' else CUSTOMER_ORGANIZATION_FIELD} "
                f"{opposite!r} while being verified as a {identity.customer_type} of "
                f"{identity.value!r}; a Customer is one kind of legal party, and the conflicting "
                "field is refused rather than erased"
            )
        recorded = (
            view.crm_organization if identity.kind == "company" else view.crm_contact
        )
        if recorded:
            if recorded != identity.value:
                raise CustomerLinkConflict(
                    f"customer {customer} belongs to "
                    f"{CUSTOMER_ORGANIZATION_FIELD if identity.kind == 'company' else 'CRM Contact'} "
                    f"{recorded!r}, not {identity.value!r}"
                )
        origin = self._crm.get_deal(view.crm_deal) if view.crm_deal else None
        if origin is not None:
            self._require_same_legal_customer(customer, origin, identity)
        if not recorded and origin is None and not registry_confirmed:
            raise CustomerLinkConflict(
                f"customer {customer} has no identity reference, no verifiable originating Deal "
                f"and no registry binding, so it cannot be shown to belong to this legal customer; "
                "reconcile it by hand rather than adopting it"
            )
        if origin is not None and origin.erpnext_customer and origin.erpnext_customer != customer:
            raise CustomerLinkConflict(
                f"customer {customer} records Deal {origin.name!r} as its origin, but that Deal "
                f"names ERPNext Customer {origin.erpnext_customer!r}; the reciprocal references "
                "disagree and neither is overwritten"
            )

    def _require_same_legal_customer(
        self, customer: str, origin: CrmDeal, identity: _LegalIdentity
    ) -> None:
        """The Deal must belong to the same legal party as the Customer being adopted.

        For a Company this is one comparison: the originating Deal's Organization is the legal
        party, and a Deal without one - or of another Organization - is not this customer's
        origin. For an Individual the checks come in the order that decides the identity: a Deal
        that names an Organization has a Company legal identity no matter which Contact its rows
        name, so it is refused before any Contact is read; only a Deal with no Organization may
        prove an Individual, and it does so with exactly one primary Contact row naming the
        expected Contact. A failed check repairs nothing: the caller refuses, and no
        reciprocal reference is written.
        """
        if identity.kind == "company":
            if origin.organization != identity.organization:
                held = origin.organization or "no Organization"
                raise CustomerLinkConflict(
                    f"customer {customer} records Deal {origin.name!r} of CRM Organization "
                    f"{held!r}, not {identity.organization!r}"
                )
            return
        if origin.organization:
            raise CustomerLinkConflict(
                f"customer {customer} records Deal {origin.name!r} of CRM Organization "
                f"{origin.organization!r} as its origin; an Individual Customer's origin cannot "
                "belong to an Organization, whatever Contact its rows name"
            )
        primaries = [row for row in origin.contacts if row.is_primary and row.contact]
        if len(primaries) != 1 or primaries[0].contact != identity.contact:
            raise CustomerLinkConflict(
                f"customer {customer} records Deal {origin.name!r}, whose primary Contact is not "
                f"{identity.contact!r}; it belongs to another individual legal party"
            )

    # -- resolution ------------------------------------------------------
    def _resolve_customer(
        self, named: str, identity: _LegalIdentity, deal: str
    ) -> str:
        """The Customer for this legal identity, or a refusal when the sources disagree.

        Both identity sources are read on every attempt - the identity field lookup and the Deal a
        Customer records as its origin, which is what a Customer created before the identity field
        existed still carries - and so is the reference the Deal or the registry already names.
        Every non-empty answer has to be the same Customer. Returning as soon as one lookup succeeds
        would let a second Customer that already claims this Deal go unnoticed, and preferring either
        source would detach the other silently, so neither is preferred: they must agree, or nothing
        is written.

        A lookup that fails is not an empty lookup: the read raises, and this never reads a failure
        as "no Customer here". When the Site has no `crm_deal` field at all the deal lookup cannot
        run, which is a capability fact rather than a failed read, and the legal identity is then the
        only source.
        """
        by_identity = (
            self._agency.find_customer_by_organization(identity.organization)
            if identity.kind == "company"
            else self._agency.find_customer_by_contact(identity.contact)
        )
        by_deal = self._agency.find_customer_by_deal(deal)
        found = {name for name in (by_identity, by_deal, named) if name}
        if len(found) > 1:
            raise CustomerLinkConflict(
                f"the identity sources disagree about the customer for this legal identity and "
                f"deal {deal!r}: the identity lookup names {by_identity or 'no customer'}, the "
                f"deal origin names {by_deal or 'no customer'} and the records name "
                f"{named or 'no customer'}; refusing to choose between them"
            )
        if found:
            candidate = found.pop()
            self._verify_customer(candidate, identity, registry_confirmed=bool(named))
            # A Customer created before the identity field existed is adopted through its
            # originating Deal or the registry binding; the identity field is completed only after
            # the origin is settled, in `_complete_identity`.
            return candidate
        record = (
            self._agency.ensure_customer(identity.display, crm_organization=identity.organization)
            if identity.kind == "company"
            else self._agency.ensure_customer(identity.display, crm_contact=identity.contact)
        )
        # Verify what came back, including a reference the durable writer replayed or reconciled:
        # the Customer must exist as a record of the right type carrying this identity.
        self._verify_customer(record.name, identity, registry_confirmed=True)
        return record.name

    def _complete_identity(self, customer: str, identity: _LegalIdentity) -> None:
        """Complete a legacy Customer's missing identity reference, once, after its origin is settled.

        A Customer adopted through its originating Deal or the registry binding may predate the
        identity fields; this writes the reference its verified identity requires. It is called
        after `_record_origin`, so a request that loses the origin race to a Deal of another legal
        party has already been refused and never reaches this write. The link methods write only an
        empty field and refuse a conflicting value, so a concurrent request of the same identity
        converges on the same value and nothing is overwritten.
        """
        if identity.kind == "company":
            self._agency.link_customer_organization(customer, identity.organization)
        else:
            self._agency.link_customer_contact(customer, identity.contact)

    def _record_origin(self, customer: str, deal: str, identity: _LegalIdentity) -> str:
        """The Customer's immutable originating Deal, established through one atomic claim.

        The assignment is a single Site-side conditional operation, not a pre-read followed by a
        PUT: two concurrent provisioning requests for one legal identity would otherwise both read
        an empty `crm_deal` and each overwrite the other's origin. The claim answers with the
        persisted origin - this request's Deal, the Deal a concurrent request committed first, or
        the origin an earlier run established on a repeat - and it never replaces an origin that
        exists. It is the sole origin assignment authority: a Site that cannot run it - a missing
        `crm_deal` capability, a missing endpoint, a refusal - stops the operation here, and there
        is no code path in this class that treats the current Deal as the origin without the
        Site's confirmation.

        A claim that returns this request's Deal is done. A claim that returns another Deal is a
        concurrent winner of the same legal Customer, not a conflict: the winning Deal is read from
        the CRM and must belong to the same legal party - the same Organization, or a Deal of no
        Organization whose single primary Contact is the expected one - and the winner is kept. A
        Deal of another legal party is refused without further writes. The winning origin's own
        `erpnext_customer` back-reference is repaired when it is genuinely missing, after the
        identity is proven; a reference naming a different Customer is a refusal, because
        overwriting it would attach the Deal to a Customer it does not name.
        """
        claim = self._agency.claim_customer_origin(customer, deal)
        if claim.origin == deal:
            return claim.origin
        origin = self._crm.get_deal(claim.origin)
        self._require_same_legal_customer(customer, origin, identity)
        if not origin.erpnext_customer:
            # The originating Deal's back-reference is missing and the relationship is proven, so
            # the reference is completed rather than left half-linked.
            self._crm.link_customer(claim.origin, customer)
        elif origin.erpnext_customer != customer:
            raise CustomerLinkConflict(
                f"customer {customer} records Deal {claim.origin!r} as its origin, but that Deal names "
                f"ERPNext Customer {origin.erpnext_customer!r}; the reciprocal references disagree "
                "and neither is overwritten"
            )
        return claim.origin

    def _remember(
        self, record: CustomerRecord, identity: _LegalIdentity, origin: str, customer: str
    ) -> CustomerRecord:
        updated = replace(
            record,
            agency=AgencyReferences(
                crm_organization=identity.organization,
                crm_contact=identity.contact,
                crm_deal=origin,
                erpnext_customer=customer,
                agency_project=record.agency.agency_project,
            ),
        )
        if updated == record:
            return record
        return self._registry.add(updated)


__all__ = [
    "COMPANY_CUSTOMER_TYPE",
    "INDIVIDUAL_CUSTOMER_TYPE",
    "CustomerBindingStore",
    "CustomerLifecycle",
    "CustomerLifecycleBlocked",
    "CustomerLinkConflict",
]
