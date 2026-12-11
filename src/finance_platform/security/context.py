"""The authorization context every operation carries.

Enforcement lives here and in the integration gateway. An agent's instructions are never the
control: the actor context is derived from the caller's identity and re-checked per operation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class ActorKind(str, Enum):
    HUMAN_APPROVER = "human_approver"
    CLIENT_FINANCE_AGENT = "client_finance_agent"
    RISK_QUALITY_AGENT = "risk_quality_agent"
    COMPANY_AGENT = "company_agent"
    SERVICE_ACCOUNT = "service_account"


class Permission(str, Enum):
    READ_CUSTOMER_DOCUMENTS = "read_customer_documents"
    PREPARE_TRANSACTION = "prepare_transaction"
    SUBMIT_TO_ERPNEXT = "submit_to_erpnext"
    APPROVE_TRANSACTION = "approve_transaction"
    REVIEW_EVIDENCE = "review_evidence"
    MANAGE_CUSTOMER_CONFIG = "manage_customer_config"


#: The baseline permission set per actor kind. Two separations are structural:
#: a client finance agent can never submit, and a risk & quality agent can never prepare or post.
ROLE_PERMISSIONS: dict[ActorKind, frozenset[Permission]] = {
    ActorKind.HUMAN_APPROVER: frozenset(
        {
            Permission.READ_CUSTOMER_DOCUMENTS,
            Permission.PREPARE_TRANSACTION,
            Permission.SUBMIT_TO_ERPNEXT,
            Permission.APPROVE_TRANSACTION,
            Permission.REVIEW_EVIDENCE,
            Permission.MANAGE_CUSTOMER_CONFIG,
        }
    ),
    ActorKind.CLIENT_FINANCE_AGENT: frozenset(
        {
            Permission.READ_CUSTOMER_DOCUMENTS,
            Permission.PREPARE_TRANSACTION,
        }
    ),
    ActorKind.RISK_QUALITY_AGENT: frozenset(
        {
            Permission.READ_CUSTOMER_DOCUMENTS,
            Permission.REVIEW_EVIDENCE,
        }
    ),
    ActorKind.COMPANY_AGENT: frozenset(),
    ActorKind.SERVICE_ACCOUNT: frozenset(
        {
            Permission.READ_CUSTOMER_DOCUMENTS,
            Permission.SUBMIT_TO_ERPNEXT,
        }
    ),
}

#: Permissions that also require the legal entity to be inside the actor's assigned set.
_ENTITY_SCOPED: frozenset[Permission] = frozenset(
    {
        Permission.READ_CUSTOMER_DOCUMENTS,
        Permission.PREPARE_TRANSACTION,
        Permission.SUBMIT_TO_ERPNEXT,
    }
)


class AuthorizationError(PermissionError):
    """The actor may not perform this operation."""


class CrossCustomerAccess(AuthorizationError):
    """The actor is not bound to the customer this operation targets."""


@dataclass(frozen=True)
class ActorContext:
    actor_id: str
    kind: ActorKind
    customer_ids: frozenset[str] = frozenset()
    legal_entities: frozenset[str] = frozenset()
    granted: frozenset[Permission] = frozenset()
    attributes: dict[str, str] = field(default_factory=dict)

    @property
    def permissions(self) -> frozenset[Permission]:
        """Baseline role permissions plus explicit grants, never a subtraction."""
        return ROLE_PERMISSIONS[self.kind] | self.granted

    def can(self, permission: Permission) -> bool:
        return permission in self.permissions


def authorize(
    actor: ActorContext,
    permission: Permission,
    *,
    customer_id: str | None = None,
    legal_entity: str | None = None,
) -> None:
    """Raise unless the actor may perform `permission` in this scope."""
    if permission not in actor.permissions:
        raise AuthorizationError(
            f"actor {actor.actor_id} ({actor.kind.value}) lacks {permission.value}"
        )
    if customer_id is not None:
        if customer_id not in actor.customer_ids:
            raise CrossCustomerAccess(
                f"actor {actor.actor_id} is not bound to customer {customer_id}"
            )
        if (
            legal_entity is not None
            and permission in _ENTITY_SCOPED
            and legal_entity not in actor.legal_entities
        ):
            raise AuthorizationError(
                f"actor {actor.actor_id} is not authorised for legal entity {legal_entity}"
            )


@dataclass(frozen=True)
class ToolScope:
    """The scope handed to an agent run. It cannot be widened by the agent."""

    run_id: str
    actor_id: str
    customer_id: str
    site: str
    legal_entities: frozenset[str]
    allowed_operations: frozenset[str]

    def permits(self, operation: str) -> bool:
        return operation in self.allowed_operations


def build_tool_scope(
    actor: ActorContext,
    *,
    run_id: str,
    customer_id: str,
    site: str,
    operations: tuple[str, ...],
) -> ToolScope:
    """Authorize the actor for this customer and mint a per-run scope.

    The scope carries no credentials and no wildcard: an operation not listed is refused by the
    gateway even if the agent asks for it.
    """
    authorize(actor, Permission.READ_CUSTOMER_DOCUMENTS, customer_id=customer_id)
    if not site:
        raise AuthorizationError("a tool scope requires an explicit ERPNext Site")
    return ToolScope(
        run_id=run_id,
        actor_id=actor.actor_id,
        customer_id=customer_id,
        site=site,
        legal_entities=actor.legal_entities,
        allowed_operations=frozenset(operations),
    )
