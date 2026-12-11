"""The integration gateway: the one place an external call is authorized.

An agent never holds a credential and never calls a customer system directly. It asks the gateway,
which validates the authenticated actor, the customer, the run, the Site, the legal entity, the
operation and the credential reference against the scope minted for that run. Project membership and
prompts are not evidence of authorization; this check is.
"""

from __future__ import annotations

from dataclasses import dataclass

from finance_platform.domain.integration_mappings import ClientRegistry, LegalEntity, MappingError
from finance_platform.security.context import (
    ActorContext,
    AuthorizationError,
    ToolScope,
)
from finance_platform.security.policy import authorize_operation


class ScopeViolation(AuthorizationError):
    """The request is outside the scope minted for this run."""


@dataclass(frozen=True)
class GatewayRequest:
    actor: ActorContext
    customer_id: str
    legal_entity: str
    site: str
    run_id: str
    operation: str
    credential_ref: str


class IntegrationGateway:
    """Validates a scoped call before any adapter is allowed to make it."""

    def __init__(self, registry: ClientRegistry, scopes: dict[str, ToolScope] | None = None) -> None:
        self._registry = registry
        self._scopes: dict[str, ToolScope] = dict(scopes or {})

    def register_scope(self, scope: ToolScope) -> None:
        self._scopes[scope.run_id] = scope

    def revoke_scope(self, run_id: str) -> None:
        self._scopes.pop(run_id, None)

    def resolve_legal_entity(
        self,
        *,
        customer_id: str,
        site: str,
        legal_entity: str,
        credential_ref: str,
        site_base_url: str = "",
    ) -> LegalEntity:
        """Return the authoritative Company mapping, never a caller-supplied Company string."""
        try:
            record = self._registry.get(customer_id)
        except MappingError as exc:
            raise ScopeViolation(
                f"customer {customer_id!r} has no trusted ERPNext Site binding"
            ) from exc
        if record.site.site_name != site:
            raise ScopeViolation("the Site does not belong to this customer")
        if record.site.secret_path != credential_ref:
            raise ScopeViolation("the credential reference is not this customer's")
        if site_base_url and record.site.base_url.rstrip("/") != site_base_url.rstrip("/"):
            raise ScopeViolation("the Site URL does not match this customer's registry binding")
        try:
            return record.site.resolve_entity(legal_entity)
        except MappingError as exc:
            raise ScopeViolation(
                f"legal entity {legal_entity!r} is not assigned to this customer's Site"
            ) from exc

    def authorize(self, request: GatewayRequest) -> ToolScope:
        scope = self._scopes.get(request.run_id)
        if scope is None:
            raise ScopeViolation(f"no live scope for run {request.run_id}")
        if scope.actor_id != request.actor.actor_id:
            raise ScopeViolation("the scope belongs to a different actor")
        if scope.actor_kind is not None and scope.actor_kind is not request.actor.kind:
            raise ScopeViolation(
                f"the scope was minted for a {scope.actor_kind.value}, "
                f"not a {request.actor.kind.value}"
            )
        if scope.customer_id != request.customer_id:
            raise ScopeViolation("the scope is bound to a different customer")
        if request.customer_id not in request.actor.customer_ids:
            raise ScopeViolation("the actor is not bound to this customer")
        if scope.site != request.site:
            raise ScopeViolation("the scope is bound to a different ERPNext Site")
        if not scope.permits(request.operation):
            raise ScopeViolation(f"operation {request.operation} is not in this scope")
        if request.legal_entity not in scope.legal_entities:
            raise ScopeViolation(f"legal entity {request.legal_entity} is not in this scope")
        # The actor-operation policy is re-checked here: membership of a scope is not authority.
        authorize_operation(
            request.actor,
            request.operation,
            customer_id=request.customer_id,
            legal_entity=request.legal_entity,
        )

        # Resolve the legal entity against the same registry used to authorize this operation.
        self.resolve_legal_entity(
            customer_id=request.customer_id,
            site=request.site,
            legal_entity=request.legal_entity,
            credential_ref=request.credential_ref,
        )
        return scope


def mint_scope_for_customer(
    actor: ActorContext,
    *,
    customer_id: str,
    site: str,
    operations: tuple[str, ...],
    run_id: str,
) -> ToolScope:
    """Convenience wrapper that mints a scope for a run against one Site."""
    from finance_platform.security.context import build_tool_scope

    return build_tool_scope(
        actor, run_id=run_id, customer_id=customer_id, site=site, operations=operations
    )
