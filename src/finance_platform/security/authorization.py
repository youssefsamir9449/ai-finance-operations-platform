"""Two authorization boundaries, kept apart on purpose.

The platform acts on two different sets of books. The **agency** boundary is the agency's own Frappe
Site: its CRM and its own ERPNext, its own Company and its own integration credential. The
**customer** boundary is one customer's ERPNext Site, one of that customer's legal entities, and that
customer's own credential reference.

They are not the same authority with a different label. A customer scope may never authorize an
agency CRM or agency ERPNext call, an agency scope may never reach a customer Site, and one
customer's scope may never reach another customer's Site. That is enforced here, at the boundary
object each adapter holds, rather than by a nullable `customer_id` a caller could leave out.

An adapter is constructed with an authorizer. The default is `DenyAll`: an adapter that was composed
without an authorization dependency refuses every privileged call before it issues a request, which
is the state a misconfigured deployment should be in.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from finance_platform.domain.integration_mappings import LegalEntity

from finance_platform.security.context import (
    ActorContext,
    AuthorizationError,
    Permission,
    authorize,
)
from finance_platform.security.gateway import GatewayRequest, IntegrationGateway
from finance_platform.security.policy import (
    CUSTOMER_OPERATIONS,
    OperationNotPermitted,
    authorize_operation,
    permission_for,
)


class AuthorizationBoundary(str, Enum):
    """Which set of books an operation is allowed to touch."""

    AGENCY = "agency"
    CUSTOMER = "customer"
    NONE = "none"


class OperationAuthorizer(Protocol):
    """What an adapter holds: permission to perform one named operation, or a refusal."""

    boundary: AuthorizationBoundary

    def authorize(self, operation: str) -> None: ...


class DenyAllAuthorizer:
    """The default. No authorization dependency was supplied, so nothing privileged may happen."""

    boundary = AuthorizationBoundary.NONE

    def __init__(self, reason: str = "no authorization dependency was supplied") -> None:
        self._reason = reason

    def authorize(self, operation: str) -> None:
        raise AuthorizationError(f"{operation} refused: {self._reason}")

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return f"DenyAllAuthorizer({self._reason!r})"


@dataclass(frozen=True)
class AgencyContext:
    """The agency's own boundary: one Site, one Company, one internal actor.

    The actor must hold `internal_operations` and must not be bound to any customer: a customer-bound
    actor that happened to hold an internal grant would blur the two boundaries, so it is refused
    here instead of being relied on to behave.
    """

    actor: ActorContext
    site: str
    company: str

    def __post_init__(self) -> None:
        if not self.site or not self.site.strip():
            raise AuthorizationError("an agency scope requires the agency's own Site")
        if not self.company or not self.company.strip():
            raise AuthorizationError("an agency scope requires the agency's own Company")
        if self.actor.customer_ids:
            raise AuthorizationError(
                "an agency scope may not be held by an actor bound to a customer"
            )
        authorize(self.actor, Permission.INTERNAL_OPERATIONS)

    def authorize_operation(self, operation: str) -> None:
        """Authorize one agency operation, and refuse anything that acts on a customer."""
        if operation in CUSTOMER_OPERATIONS:
            raise OperationNotPermitted(
                f"{operation} acts on a customer's systems and is not an agency operation"
            )
        permission = permission_for(operation)
        if permission is not Permission.INTERNAL_OPERATIONS:
            raise OperationNotPermitted(
                f"{operation} is not an agency operation; it requires {permission.value}"
            )
        authorize(self.actor, permission)


class AgencyAuthorizer:
    """Authorizes the agency's own CRM and ERPNext operations."""

    boundary = AuthorizationBoundary.AGENCY

    def __init__(self, context: AgencyContext) -> None:
        self.context = context

    def authorize(self, operation: str) -> None:
        self.context.authorize_operation(operation)

    @property
    def site(self) -> str:
        return self.context.site

    @property
    def transport_base_url(self) -> str:
        """The endpoint this authority is valid for. A client bound to it must talk to this URL."""
        return self.context.site

    @property
    def company(self) -> str:
        return self.context.company

    @property
    def actor_id(self) -> str:
        return self.context.actor.actor_id

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return (
            f"AgencyAuthorizer(site={self.context.site!r}, company={self.context.company!r}, "
            f"actor={self.context.actor.actor_id!r})"
        )


@dataclass(frozen=True)
class CustomerContext:
    """One customer's boundary: their Site, their legal entity, their credential reference.

    The gateway is the authority, not this object: every call is re-checked against the scope minted
    for this run, the actor-operation policy, the customer's own Site binding and the credential
    reference the binding names.
    """

    gateway: IntegrationGateway
    actor: ActorContext
    customer_id: str
    site: str
    legal_entity: str
    credential_ref: str
    run_id: str
    #: The customer's Site URL, when the caller knows it. A client bound to this context must talk to
    #: this endpoint; empty means the gateway and the binding are the only checks.
    site_base_url: str = ""

    def __post_init__(self) -> None:
        for label, value in (
            ("customer", self.customer_id),
            ("Site", self.site),
            ("legal entity", self.legal_entity),
            ("credential reference", self.credential_ref),
            ("run", self.run_id),
        ):
            if not value or not str(value).strip():
                raise AuthorizationError(f"a customer scope requires an explicit {label}")

    def resolve_legal_entity(self) -> LegalEntity:
        return self.gateway.resolve_legal_entity(
            customer_id=self.customer_id,
            site=self.site,
            legal_entity=self.legal_entity,
            credential_ref=self.credential_ref,
            site_base_url=self.site_base_url,
        )

    def authorize_operation(self, operation: str) -> None:
        self.gateway.authorize(
            GatewayRequest(
                actor=self.actor,
                customer_id=self.customer_id,
                legal_entity=self.legal_entity,
                site=self.site,
                run_id=self.run_id,
                operation=operation,
                credential_ref=self.credential_ref,
            )
        )


class CustomerAuthorizer:
    """Authorizes one customer's Site operations through the integration gateway."""

    boundary = AuthorizationBoundary.CUSTOMER

    def __init__(self, context: CustomerContext) -> None:
        self.context = context
        # Snapshot the registry-resolved mapping. Each operation checks it has not changed.
        self._legal_entity_binding = context.resolve_legal_entity()

    @property
    def company(self) -> str:
        return self._legal_entity_binding.name

    @property
    def company_currency(self) -> str:
        return self._legal_entity_binding.currency.strip().upper()

    @property
    def legal_entity(self) -> str:
        return self.context.legal_entity

    @property
    def credential_ref(self) -> str:
        return self.context.credential_ref

    def authorize(self, operation: str) -> None:
        if self.context.resolve_legal_entity() != self._legal_entity_binding:
            raise AuthorizationError(
                "the customer legal-entity Company binding changed after this authority was composed"
            )
        self.context.authorize_operation(operation)

    @property
    def site(self) -> str:
        return self.context.site

    @property
    def transport_base_url(self) -> str:
        return self.context.site_base_url

    @property
    def customer_id(self) -> str:
        return self.context.customer_id

    @property
    def run_id(self) -> str:
        return self.context.run_id

    @property
    def site_base_url(self) -> str:
        return self.context.site_base_url

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return (
            f"CustomerAuthorizer(customer={self.context.customer_id!r}, "
            f"site={self.context.site!r}, run={self.context.run_id!r})"
        )


def authorize_operation_for(actor: ActorContext, operation: str, **scope: object) -> Permission:
    """Convenience re-export so callers do not import two modules to authorize one operation."""
    return authorize_operation(actor, operation, **scope)  # type: ignore[arg-type]


__all__ = [
    "AgencyAuthorizer",
    "AgencyContext",
    "AuthorizationBoundary",
    "CustomerAuthorizer",
    "CustomerContext",
    "DenyAllAuthorizer",
    "OperationAuthorizer",
    "authorize_operation_for",
]
