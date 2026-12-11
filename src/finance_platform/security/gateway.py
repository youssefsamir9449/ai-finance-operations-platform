"""The integration gateway: the one place an external call is authorized.

An agent never holds a credential and never calls a customer system directly. It asks the gateway,
which validates the authenticated actor, the customer, the run, the Site, the legal entity, the
operation and the credential reference against the scope minted for that run. Project membership and
prompts are not evidence of authorization; this check is.
"""

from __future__ import annotations

from dataclasses import dataclass

from finance_platform.domain.integration_mappings import ClientRegistry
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

        # The Site and credential must come from the customer's own binding, never from the caller.
        record = self._registry.get(request.customer_id)
        if record.site.site_name != request.site:
            raise ScopeViolation("the Site does not belong to this customer")
        record.site.resolve_entity(request.legal_entity)
        if record.site.secret_path != request.credential_ref:
            raise ScopeViolation("the credential reference is not this customer's")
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
