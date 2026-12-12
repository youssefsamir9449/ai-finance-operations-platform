"""Client-to-Site, client-to-agent and legal-entity mappings.

The mapping is the control that stops a correctly-scoped agent from writing into the wrong
customer's accounting environment. There is no default Site.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class MappingError(LookupError):
    """Base class for mapping failures."""


class UnknownCustomer(MappingError):
    pass


class UnknownLegalEntity(MappingError):
    pass


@dataclass(frozen=True)
class LegalEntity:
    code: str
    name: str
    country: str
    currency: str
    #: The payable control account for this Company. Part of the approved payload, because it decides
    #: where the creditor posting lands.
    payable_account: str = ""
    #: The default tax account for this Company. Also part of the approved payload.
    default_tax_account: str = ""
    #: Where the expense side of a line posts. Resolved from the exact customer and entity binding,
    #: never from the document and never from an agent: an invoice may state a tax rate, but it
    #: cannot grant itself an account.
    default_expense_account: str = ""
    #: The cost centre a line posts at when the document does not name one. Configuration, not a
    #: document value, so it is recorded with a configuration origin.
    default_cost_center: str = ""
    #: The project a line posts against, when the entity posts to one by default.
    default_project: str = ""


@dataclass(frozen=True)
class ErpNextSiteBinding:
    """One customer's ERPNext Site, its own credential reference, and its legal entities.

    A binding without a secret path is not a binding: the platform would have a Site it can address
    and no credential it is allowed to use, and the tempting next step is a shared one. It is refused
    at construction instead.
    """

    site_name: str
    base_url: str
    secret_path: str
    legal_entities: tuple[LegalEntity, ...]
    company_currency: str

    def __post_init__(self) -> None:
        if not self.site_name or not self.site_name.strip():
            raise MappingError("an ERPNext Site binding requires a Site name")
        if not self.base_url or not self.base_url.strip():
            raise MappingError(f"the Site binding for {self.site_name} requires a Site URL")
        if not self.secret_path or not self.secret_path.strip():
            raise MappingError(
                f"the Site binding for {self.site_name} requires its own OpenBao secret path"
            )
        if not self.legal_entities:
            raise MappingError(
                f"the Site binding for {self.site_name} requires at least one legal entity"
            )

    def resolve_entity(self, code: str) -> LegalEntity:
        for entity in self.legal_entities:
            if entity.code == code:
                return entity
        raise UnknownLegalEntity(f"{code} is not assigned to this Site binding")


@dataclass(frozen=True)
class EuronBinding:
    project_id: str
    agent_ids: tuple[str, ...]

    def resolve_agent(self, agent_id: str) -> str:
        if agent_id not in self.agent_ids:
            raise MappingError(f"agent {agent_id} is not provisioned for this customer")
        return agent_id


@dataclass(frozen=True)
class AgencyReferences:
    """The agency-side records that belong to one customer.

    These are references, never copies: the platform is the authority for the mapping, and the CRM
    and the agency ERPNext own the records themselves. Any of them may be empty until that step of
    the engagement has happened.
    """

    crm_organization: str = ""
    crm_contact: str = ""
    crm_deal: str = ""
    erpnext_customer: str = ""
    agency_project: str = ""


@dataclass(frozen=True)
class CustomerRecord:
    customer_id: str
    site: ErpNextSiteBinding
    euron: EuronBinding
    agency: AgencyReferences = AgencyReferences()


class ClientRegistry(Protocol):
    def get(self, customer_id: str) -> CustomerRecord: ...


class InMemoryClientRegistry:
    """Local and test registry. Production reads the same shape from the durable one.

    It is process-local and empty on restart, which is why it says `durable = False`: a deployment that
    composed it would have no bindings after a restart and would authorize nothing, and the worker
    refuses to compose it outside local development and CI.
    """

    durable = False

    def __init__(self, records: tuple[CustomerRecord, ...] = ()) -> None:
        self._records = {record.customer_id: record for record in records}

    def add(self, record: CustomerRecord) -> None:
        self._records[record.customer_id] = record

    def get(self, customer_id: str) -> CustomerRecord:
        try:
            return self._records[customer_id]
        except KeyError as exc:
            raise UnknownCustomer(f"no Site binding for customer {customer_id}") from exc

    def customers(self) -> tuple[str, ...]:
        return tuple(self._records)


def resolve_site(
    registry: ClientRegistry, customer_id: str, legal_entity: str
) -> tuple[CustomerRecord, LegalEntity]:
    """Resolve the one Site a customer's document may be written to."""
    record = registry.get(customer_id)
    entity = record.site.resolve_entity(legal_entity)
    return record, entity
